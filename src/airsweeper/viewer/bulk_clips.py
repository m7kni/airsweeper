"""Prepare complete raw clips for unexplained signals in the local viewer."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

import psycopg
from psycopg_pool import PoolTimeout

from airsweeper import config
from airsweeper.viewer import build_clips, files
from airsweeper.viewer.db import Database
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.media import signal
from airsweeper.viewer.media.survey_source import Archive
from airsweeper.viewer.refresh import media
from airsweeper.viewer.settings import Root, resolve


def _check(root: Path, seal: media._Seal, uid: UUID) -> bool:
    # A seal time of zero makes the worker verify even unchanged clip files.
    contents = media._read(root, seal, None, lambda: None)
    return (
        not isinstance(contents, str)
        and contents.info["uid"] == uid
        and bool(contents.clips)
        and all(row["state"] == "available" for row in contents.clips)
    )


def _append(folder: Path, extra: Path) -> int:
    """Combine checked single-range builds only inside the private staging area."""
    with closing(sqlite3.connect(folder / "clips.db")) as db:
        db.execute("ATTACH DATABASE ? AS extra", (str(extra / "clips.db"),))
        db.execute("INSERT INTO main.clip SELECT * FROM extra.clip")
        db.commit()
    added = 0
    for part in (extra / "clips").iterdir():
        added += part.stat().st_size
        part.rename(folder / "clips" / part.name)
    return added


def _publish(
    output: Path,
    seal: media._Seal,
    uid: UUID,
    archive: Archive,
    cuts: set[tuple[int, int]],
    budget: int,
) -> int:
    """Return bytes published, or zero if the whole recording won't fit."""
    if not budget:
        return 0
    final = output.joinpath(*seal.folder)
    with TemporaryDirectory(dir=output, prefix=".bulk-") as scratch:
        root = Path(scratch)
        first, *rest = sorted(cuts)
        folder = build_clips.build(archive.root, archive.name, uid, root, *first)
        (folder / "manifest.json").unlink()
        # Stop staging once even the files without the final index exceed the budget.
        payload = sum(p.stat().st_size for p in folder.rglob("*") if p.is_file())
        for cut in rest:
            if payload >= budget:
                return 0
            with TemporaryDirectory(dir=root) as part:
                made = build_clips.build(archive.root, archive.name, uid, Path(part), *cut)
                payload += _append(folder, made)
        if payload >= budget:
            return 0
        if Archive.open(archive.root, archive.name, lambda: None) != archive:
            raise files._changed()
        listed = {}
        size = 0
        for path in folder.rglob("*"):
            if path.is_file():
                size += path.stat().st_size
                with path.open("rb") as fd:
                    listed[path.relative_to(folder).as_posix()] = hashlib.file_digest(
                        fd, "sha256"
                    ).hexdigest()
        manifest = folder / "manifest.json"
        manifest.write_text(json.dumps({"files": listed}), encoding="utf-8")
        size += manifest.stat().st_size
        if size > budget:
            return 0
        if not _check(root, seal, uid):
            raise ValueError("incomplete clip set")
        final.parent.mkdir(parents=True, exist_ok=True)
        folder.rename(final)
        return size


def _reason(place: signal._Place) -> str:
    codes = {why["code"] for why in place.why}
    for reason in ("encrypted", "excluded", "unreadable"):
        if reason in codes:
            return reason
    if codes & {"waiting", "original_removed", "folder_missing", "file_missing"}:
        return "missing_original"
    if codes & signal._LOST:
        return "unreadable"
    return "incomplete"


async def _recording(
    db: Database, uid: UUID, source: Root, output: Path, budget: int, counts: Counter[str]
) -> None:
    plan = hashlib.sha256(f"airsweeper.survey.clip:{uid.hex}".encode()).hexdigest()
    seal = media._Seal(plan, 1, 1, "", 0)
    final = output.joinpath(*seal.folder)
    if any(path.is_symlink() for path in (final, final.parent, final.parent.parent)):
        counts["partial"] += 1
        return
    existing = final.exists()
    if existing:
        try:
            good = _check(output, seal, uid)
        except Problem:
            good = False
        if not good:
            counts["partial"] += 1
            return
        counts["existing"] += 1
    cuts: set[tuple[int, int]] = set()
    archive = None
    lane = files.Lane()
    async with db.read() as conn:
        rows = await conn.execute(
            """SELECT key,seconds,freq_hz FROM viewer_derived.unknown_signal
            WHERE recording=%s AND family IS NOT NULL AND checked_reason IS NULL ORDER BY t,key""",
            (uid,),
        )
        for key, seconds, freq in await rows.fetchall():
            if not seconds or not freq:
                counts["incomplete"] += 1
                continue
            place = await signal._find(
                conn, signal.Where(uid.hex, key), root=None if existing else source, lane=lane
            )
            if place.asked.kind != "observation" or place.asked.protocol != "unknown":
                counts["stale"] += 1
                continue
            if existing and place.known is None and any(w["code"] == "waiting" for w in place.why):
                counts["pending"] += 1
                continue
            whole = next(
                (
                    one
                    for one in place.clips
                    if one.complete and one.clip.whole and one.clip.first <= place.asked.first
                ),
                None,
            )
            if whole is None:
                counts[_reason(place)] += 1
            elif whole.archive is None:
                counts["covered"] += 1
            else:
                if archive is not None and archive != whole.archive:
                    raise files._changed()
                archive = whole.archive
                cut = (whole.clip.first, whole.clip.samples)
                if cut in cuts:
                    counts["duplicates"] += 1
                cuts.add(cut)
    if archive is not None:
        size = _publish(output, seal, uid, archive, cuts, budget)
        if size:
            counts["bytes"] += size
            counts["sets"] += 1
            counts["clips"] += len(cuts)
        else:
            counts["budget"] += 1


async def _run(dsn: str, source: Root, output: Path, budget: int) -> Counter[str]:
    counts = Counter(bytes=0, clips=0, sets=0)
    db = Database(dsn)
    await db.open()
    try:
        async with db.read(seconds=60) as conn:
            rows = await conn.execute("""SELECT DISTINCT recording FROM viewer_derived.unknown_signal
                WHERE family IS NOT NULL AND checked_reason IS NULL ORDER BY recording""")
            recordings = await rows.fetchall()
        counts["recordings"] = len(recordings)
        for (uid,) in recordings:
            try:
                await _recording(db, uid, source, output, budget - counts["bytes"], counts)
            except Problem, ValueError, sqlite3.Error:
                counts["unreadable_set"] += 1
        return counts
    finally:
        await db.close()


def main(argv: list[str] | None = None) -> int:
    """Run only on request. Print aggregate counts, not paths or recording keys."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path, help="prepared survey data folder")
    parser.add_argument("--prefix", required=True, help="data folder prefix in the recording paths")
    parser.add_argument("--config", required=True, type=Path, help="viewer configuration")
    parser.add_argument("--bytes", required=True, type=int, help="maximum new sealed bytes")
    args = parser.parse_args(argv)
    if args.bytes < 1:
        parser.error("the byte budget must be positive")
    try:
        settings = resolve(config.load(args.config).viewer, args.config.parent)
        clips = settings.roots.get("clips")
        if not clips or not clips.folder.is_dir():
            parser.exit(1, "Mount the configured clips folder first.\n")
        counts = asyncio.run(
            _run(settings.read_dsn, Root(args.prefix, args.data), clips.folder, args.bytes)
        )
    except config.ConfigError, OSError, psycopg.Error, PoolTimeout:
        parser.exit(1, "Could not finish the batch. Check viewer settings, storage and database.\n")
    print(json.dumps(counts, sort_keys=True))
    return 0
