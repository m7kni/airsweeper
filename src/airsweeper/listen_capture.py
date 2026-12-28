"""Attach an available SigMF capture to a recording already loaded by listen_search.

Result-only imports do not call this adapter. It neither needs nor changes the source
bundle, the sidecar or the samples. The caller owns the mapping of tiers to roots.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from psycopg import Connection

from airsweeper import sigmf


def _inside(root: Path, path: Path) -> Path:
    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(root) or not resolved.is_file():
        raise ValueError(f"{path.name}: expected a regular file under the media root")
    return resolved


def _samples(path: Path, meta: sigmf.Meta) -> tuple[int, bytes]:
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        if not meta.file.endswith(".zst") and before.st_size != meta.samples * meta.sample_bytes:
            raise ValueError(f"{path.name}: sample size disagrees with the sidecar")
        digest = hashlib.file_digest(stream, "sha256").digest()
        after = path.stat()
        if not os.path.samestat(before, after) or before.st_ctime_ns != after.st_ctime_ns:
            raise ValueError(f"{path.name}: samples changed during import")
    return before.st_size, digest


def _profile(pg: Connection, meta: sigmf.Meta) -> int:
    settings = (meta.radio, meta.format, meta.rate_hz, meta.usable_hz, meta.gain, meta.synthetic)
    pg.execute(
        """INSERT INTO radio.receiver_profile(radio,format,rate_hz,usable_hz,gain,synthetic)
           VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
        settings,
    )
    row = pg.execute(
        """SELECT id FROM radio.receiver_profile WHERE
           (radio,format,rate_hz,usable_hz,gain,synthetic) IS NOT DISTINCT FROM (%s,%s,%s,%s,%s,%s)""",
        settings,
    ).fetchone()
    if row is None:
        raise ValueError(f"{meta.name}: receiver profile disappeared during import")
    return row[0]


def ingest(
    pg: Connection,
    recording_id: int,
    sidecar: Path,
    *,
    root: Path,
    tier: str,
    pass_key: str | None = None,
) -> None:
    """Register sealed samples under one tier root. Use a distinct key per named pass run.

    Replays can register a further copy but cannot replace a file's digest or change
    the capture details. An outer loader transaction, if any, still owns the commit.
    """
    root = root.resolve(strict=True)
    sidecar = _inside(root, sidecar)
    meta = sigmf.read_meta(sidecar)
    if meta.removed:
        raise ValueError(f"{sidecar.name}: samples marked removed")
    if bool(meta.pass_name) != (pass_key is not None):
        raise ValueError(f"{sidecar.name}: supply a pass key only for a named pass")
    if any(not 0 <= offset <= meta.samples or missing <= 0 for offset, missing in meta.gaps) or (
        meta.dropped is not None and sum(count for _, count in meta.gaps) > meta.dropped
    ):
        raise ValueError(f"{sidecar.name}: invalid sample gap")
    data = _inside(root, sidecar.parent / meta.file)
    path = data.relative_to(root).as_posix()
    size, digest = _samples(data, meta)
    with pg.transaction():
        previous = pg.execute(
            """SELECT receiver_profile_id,capture_pass_key,visit,part,dropped
               FROM radio.recording WHERE id=%s AND start=%s AND centre_hz=%s AND rate=%s
               AND (radio IS NULL OR radio=%s) FOR UPDATE""",
            (recording_id, meta.start, meta.centre_hz, meta.rate_hz, meta.radio),
        ).fetchone()
        if previous is None:
            raise ValueError(f"{sidecar.name}: no matching recording")
        if pass_key is not None:
            pg.execute(
                """INSERT INTO radio.capture_pass(pass_key,name) VALUES (%s,%s)
                   ON CONFLICT DO NOTHING""",
                (pass_key, meta.pass_name),
            )
            if pg.execute(
                "SELECT name FROM radio.capture_pass WHERE pass_key=%s", (pass_key,)
            ).fetchone() != (meta.pass_name,):
                raise ValueError(f"{sidecar.name}: conflicting pass name")
        capture = (_profile(pg, meta), pass_key, meta.visit, meta.part, meta.dropped)
        if previous[0] is None:
            pg.execute(
                """UPDATE radio.recording SET receiver_profile_id=%s,capture_pass_key=%s,
                   visit=%s,part=%s,dropped=%s WHERE id=%s""",
                (*capture, recording_id),
            )
            with pg.cursor() as cur:
                cur.executemany(
                    """INSERT INTO radio.capture_gap(recording_id,ordinal,sample_offset,missing)
                       VALUES (%s,%s,%s,%s)""",
                    ((recording_id, i, *gap) for i, gap in enumerate(meta.gaps)),
                )
        else:
            gaps = pg.execute(
                """SELECT sample_offset,missing FROM radio.capture_gap
                   WHERE recording_id=%s ORDER BY ordinal""",
                (recording_id,),
            ).fetchall()
            if previous != capture or tuple(gaps) != meta.gaps:
                raise ValueError(f"{sidecar.name}: conflicting capture details")
        pg.execute(
            """INSERT INTO radio.media_asset(tier,relative_path,recording_id,size_bytes,sha256)
               VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
            (tier, path, recording_id, size, digest),
        )
        asset = pg.execute(
            """SELECT recording_id,size_bytes,sha256 FROM radio.media_asset
               WHERE tier=%s AND relative_path=%s""",
            (tier, path),
        ).fetchone()
        if asset != (recording_id, size, digest):
            raise ValueError(f"{path}: conflicting media asset")
