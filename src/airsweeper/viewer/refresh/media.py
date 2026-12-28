"""Read finished clip sets into the catalogue, and notice files that have gone or changed.

docs/viewer/clip-format.md describes the files. A run lists the sets and reads only those whose
manifest is new. Each set commits alone, so a run that is cut short goes on where it stopped.
Nothing from a set is used unless its manifest lists it and its digest matches.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import sys
import tempfile
import time
from collections.abc import Callable, Generator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from airsweeper.harvest.move_schema import ACCEPTED_ROOTS
from airsweeper.viewer import files, jobs, refresh
from airsweeper.viewer.db import Database
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.files import Step

_LOCK = 319000405
_BUDGET = 240.0
# A page must not wait for a share, but this may: the share is busy while clips are being made.
_PATIENCE = 30.0
_MOST_INDEX = 4 << 30
_MOST_TILES = 1 << 40
_MOST_COUNT = 1 << 53
MASKED = "tetra"  # in sets without a mark, only clips with items of this type can be partly silent

_DIGEST = re.compile("[0-9a-f]{64}")
_SHORT_DIGEST = re.compile("[0-9a-f]{32}")
_NUMBER = re.compile("0|[1-9][0-9]{0,17}")
_lane = files.Lane(_PATIENCE)


@dataclass(frozen=True, slots=True)
class _Seal:
    """A set with a manifest. One without is still being written."""

    plan: str
    ordinal: int
    attempt: int
    stamp: str
    sealed: int

    @property
    def folder(self) -> tuple[str, ...]:
        return self.plan, str(self.ordinal), str(self.attempt)


@dataclass(slots=True)
class _Contents:
    seal: str
    info: dict[str, Any]
    clips: list[dict[str, Any]]
    skips: list[tuple[Any, ...]]
    spectrum: dict[str, Any]


@dataclass(frozen=True, slots=True)
class _Stored:
    """A file as the manifest or the catalogue knows it."""

    name: str
    digest: str
    bytes: int | None = None


Listing = dict[str, tuple[int, int]]  # name: size and time


@contextmanager
def _opened(root: Path, parts: tuple[str, ...], step: Step) -> Generator[int]:
    folder = files._open(root, parts, step) if parts else files._open_root(root)
    try:
        if not stat.S_ISDIR(os.fstat(folder).st_mode):
            raise files._refused()
        yield folder
    finally:
        os.close(folder)


def _names(root: Path, parts: tuple[str, ...], fits: re.Pattern[str], step: Step) -> list[str]:
    with _opened(root, parts, step) as folder, os.scandir(folder) as entries:
        found = []
        for entry in entries:
            step()
            if fits.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False):
                found.append(entry.name)
        return found


def _bad_format() -> Problem:
    return Problem("bad_format", "This clip set does not have the documented format.", 500)


def _gone(problem: Problem) -> bool:
    return files._code(problem) in ("file_missing", "folder_missing")


def _walk(root: Path, step: Step) -> dict[tuple[str, int], _Seal]:
    """The newest finished set of each recording. An error means that nothing is known."""
    with _opened(root, (), step) as top:
        if files._empty(top):
            raise files._not_mounted()
    found = {}
    for plan in _names(root, (), _DIGEST, step):
        for ordinal in _names(root, (plan,), _NUMBER, step):
            if int(ordinal) >= 1 << 31:
                continue
            try:
                attempts = _names(root, (plan, ordinal), _NUMBER, step)
                with _opened(root, (plan, ordinal), step) as folder:
                    for attempt in sorted(attempts, key=int, reverse=True):
                        step()
                        try:
                            info = os.stat(
                                f"{attempt}/manifest.json", dir_fd=folder, follow_symlinks=False
                            )
                        except FileNotFoundError:
                            continue
                        stamp = f"{attempt}:{info.st_size}:{info.st_mtime_ns}"
                        found[plan, int(ordinal)] = _Seal(
                            plan, int(ordinal), int(attempt), stamp, info.st_mtime_ns
                        )
                        break
            except Problem as problem:
                if not _gone(problem):  # it was moved while we looked
                    raise
    return found


def _whole(value: Any, least: int = 0) -> int:
    if type(value) is not int or not least <= value <= _MOST_COUNT:
        raise ValueError
    return value


def _positive(value: Any) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError
    return float(value)


def _moment(value: Any) -> datetime:
    found = datetime.fromisoformat(value)
    if found.tzinfo is None:
        raise ValueError
    return found


def _bytes(
    root: Path, parts: tuple[str, ...], step: Step, take: Callable[[bytes], object], most: int
) -> tuple[int, str]:
    """Read a file once. Give its size and digest."""
    digest = hashlib.sha256()

    def both(part: bytes) -> None:
        digest.update(part)
        take(part)

    return files._scan(root, parts, most, step, both), digest.hexdigest()


def _listed(
    root: Path,
    folder: tuple[str, ...],
    manifest: dict[str, str],
    name: str,
    step: Step,
    take: Callable[[bytes], object] = lambda part: None,
    most: int = files.MOST_MANIFEST,
) -> int:
    """Read a file of a set and refuse one that is not what the manifest says. Give its size."""
    size, digest = _bytes(root, (*folder, *name.split("/")), step, take, most)
    if manifest.get(name) != digest:
        raise files._changed()
    return size


def _files(root: Path, folder: tuple[str, ...], step: Step) -> Listing:
    found = {}
    try:
        with _opened(root, folder, step) as opened, os.scandir(opened) as entries:
            for entry in entries:
                step()
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    found[entry.name] = info.st_size, info.st_mtime_ns
    except Problem as problem:
        if not _gone(problem):
            raise
    return found


def _compare(
    root: Path,
    folder: tuple[str, ...],
    wanted: tuple[_Stored, ...],
    listing: Listing,
    sealed: int,
    seen: int,
    step: Step,
) -> tuple[str, int]:
    """The state of files that belong together, and the time up to which they need no reading.

    The manifest is the last file of a set. So one with a later time was written afterwards, and
    only its bytes can tell whether it is still the same. Reading every clip would take days.
    """
    trusted = max(sealed, seen)
    for one in wanted:
        if one.name not in listing:
            return "missing", seen
        size, written = listing[one.name]
        if one.bytes not in (None, size) or not size:
            return "changed", seen
        if written > trusted:
            try:
                digest = _bytes(root, (*folder, one.name), step, lambda part: None, _MOST_TILES)[1]
            except Problem as problem:
                if _gone(problem):
                    return "missing", seen
                if problem.body["error"]["retry"]:
                    raise
                return "changed", seen
            if digest != one.digest:
                return "changed", seen
            seen = max(seen, written)
    return "available", seen


def _clip_files(clip: dict[str, Any]) -> tuple[_Stored, ...]:
    return (
        _Stored(f"{clip['key']}.sigmf-data.zst", clip["sha256"], clip["bytes"]),
        _Stored(f"{clip['key']}.sigmf-meta", clip["meta_sha256"]),
    )


def _spectrum_files(found: dict[str, Any]) -> tuple[_Stored, ...]:
    return (
        _Stored("tiles.bin", found["sha256"], found["bytes"]),
        _Stored("index.json", found["index_sha256"], found["index_bytes"]),
    )


def _kept(data: bytearray, clip: dict[str, Any], rate_hz: int) -> str | None:
    """The samples of the recording that are not stored as silence, as PostgreSQL writes ranges."""
    places = json.loads(data)["global"].get("airsweeper:kept_samples")
    if places is None:
        return None
    ranges = []
    for first, count in places:
        a, b = _whole(first), _whole(first) + _whole(count, 1)
        start = clip["first"] + a * rate_hz // clip["rate_hz"]
        stop = clip["first"] - (-b * rate_hz // clip["rate_hz"])
        ranges.append(f"[{start},{stop})")
    return "{" + ",".join(ranges) + "}"


def _uid(value: Any) -> UUID | None:
    """The identity that the search copy gives a recording, from the name in its result."""
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError
    # listen_search.sync does the same.
    name = value if _DIGEST.fullmatch(value) else hashlib.sha256(value.encode()).hexdigest()
    return UUID(hex=name[:32])


def _optional(db: sqlite3.Connection, table: str, column: str) -> str:
    """A column that older sets do not have, or NULL in its place."""
    there = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
    return column if column in there else "NULL"


def _table(path: Path, seal: _Seal, manifest: dict[str, str]) -> tuple[dict, list, list, dict]:
    """What clips.db says, checked against the folder it was in and the manifest."""
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        info = {key: json.loads(value) for key, value in db.execute("SELECT key,value FROM info")}
        if (info["plan"], info["ordinal"], str(info["attempt"])) != (
            seal.plan,
            seal.ordinal,
            str(seal.attempt),
        ):
            raise ValueError
        clips, silent = [], {}
        for row in db.execute(
            f"""SELECT key,centre_hz,flat_width_hz,rate_hz,samples,source_first,source_samples,
            start_utc,scale,bytes,sha256,{_optional(db, "clip", "partly_silent")}
            FROM clip ORDER BY source_first,key"""
        ):
            key, centre, width, rate, stored, first, samples, start, scale, size, digest, part = row
            if part not in (None, 0, 1):
                raise ValueError
            if not isinstance(key, str) or not _DIGEST.fullmatch(key):
                raise ValueError
            if manifest[f"clips/{key}.sigmf-data.zst"] != digest:
                raise ValueError
            silent[key] = part
            clips.append(
                {
                    "key": key,
                    "first": _whole(first),
                    "samples": _whole(samples, 1),
                    "centre_hz": _whole(centre),
                    "width_hz": _positive(width),
                    "rate_hz": _whole(rate, 1),
                    "stored": _whole(stored, 1),
                    "scale": _positive(scale),
                    "start": _moment(start),
                    "kept": None,
                    "bytes": _whole(size, 1),
                    "sha256": digest,
                    "meta_sha256": manifest[f"clips/{key}.sigmf-meta"],
                }
            )
        skips = [
            (
                *(str(kind), str(protocol or ""), _whole(freq), str(reason)[:200]),
                *(None if short is None else str(short)[:40], _whole(items)),
            )
            for kind, protocol, freq, reason, short, items in db.execute(
                f"""SELECT kind,protocol,frequency_hz,reason,{_optional(db, "skipped", "code")},items
                FROM skipped"""
            )
        ]
        # Without the mark, the sidecar has to say it.
        for (key,) in db.execute("SELECT DISTINCT clip FROM clip_item WHERE protocol=?", (MASKED,)):
            if silent.get(key, 0) is None:
                silent[key] = -1
        kept = {
            "start": _moment(info["source_start"]),
            "centre_hz": _whole(info["source_centre_hz"]),
            "rate_hz": _whole(info["source_rate_hz"], 1),
            "samples": _whole(info["source_samples"]),
            "uid": _uid(info.get("recording_uid")),
        }
        return kept, clips, skips, silent


def _picture(data: bytearray, tiles: int, info: dict[str, Any]) -> dict[str, Any]:
    """What the index of the spectrum says, once every tile is known to lie inside the file."""
    index = json.loads(data)
    if index["version"] != 1:
        raise ValueError
    if (index["rate_hz"], index["centre_hz"]) != (info["rate_hz"], info["centre_hz"]):
        raise ValueError
    levels = [
        {
            "bins": _whole(level["bins"], 1),
            "rows": _whole(level["rows"]),
            "bin_hz": _positive(level["bin_hz"]),
            "row_seconds": _positive(level["row_seconds"]),
            "planes": [str(plane) for plane in level["planes"]],
        }
        for level in index["levels"]
    ]
    for level, _, _, _, offset, length, _, *_ in index["tiles"]:
        if _whole(level) >= len(levels) or _whole(offset) + _whole(length, 1) > tiles:
            raise ValueError
    if (digests := index.get("tile_digests")) is not None and (
        len(digests) != len(index["tiles"]) or not all(map(_SHORT_DIGEST.fullmatch, digests))
    ):
        raise ValueError
    finest = index["levels"][0] if levels else {"rows": 0, "row_seconds": 0.0}
    half = info["rate_hz"] / 2
    return {
        "low_hz": round(info["centre_hz"] - half),
        "high_hz": round(info["centre_hz"] + half),
        "seconds": float(finest["rows"] * finest["row_seconds"]),
        "levels": levels,
        "finest_hz": min((level["bin_hz"] for level in levels), default=None),
        "finest_seconds": min((level["row_seconds"] for level in levels), default=None),
    }


def _read(root: Path, seal: _Seal, before: str | None, step: Step) -> _Contents | str:
    """Read one set. Give only the digest of its manifest if that is the one from before."""
    folder = seal.folder
    data = bytearray()
    _, digest = _bytes(root, (*folder, "manifest.json"), step, data.extend, files.MOST_MANIFEST)
    if digest == before:
        return digest
    try:
        manifest = json.loads(data)["files"]
        if not all(isinstance(v, str) and _DIGEST.fullmatch(v) for v in manifest.values()):
            raise ValueError
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch, "clips.db")
            with path.open("wb") as copy:
                _listed(root, folder, manifest, "clips.db", step, copy.write, _MOST_INDEX)
            info, clips, skips, silent = _table(path, seal, manifest)
        written = _files(root, (*folder, "spectrum"), step)
        index = bytearray()
        index_bytes = _listed(root, folder, manifest, "spectrum/index.json", step, index.extend)
        # One file for each set, so its bytes are compared now. Later reads take single tiles.
        tiles = _listed(root, folder, manifest, "spectrum/tiles.bin", step, most=_MOST_TILES)
        spectrum = {
            **_picture(index, tiles, info),
            "bytes": tiles,
            "sha256": manifest["spectrum/tiles.bin"],
            "index_bytes": index_bytes,
            "index_sha256": manifest["spectrum/index.json"],
        }
        spectrum["state"] = "available"
        spectrum["seen"] = max((at for _, at in written.values()), default=0)
        listing = _files(root, (*folder, "clips"), step)
        for clip in clips:
            clip["state"], clip["seen"] = _compare(
                root, (*folder, "clips"), _clip_files(clip), listing, seal.sealed, 0, step
            )
            if silent[clip["key"]]:
                clip["kept"] = "{}"  # nothing is known to be there until the sidecar says so
                side = bytearray()
                name = f"clips/{clip['key']}.sigmf-meta"
                try:
                    _listed(root, folder, manifest, name, step, side.extend)
                except Problem as problem:
                    if problem.body["error"]["retry"]:
                        raise
                    clip["state"] = "missing" if _gone(problem) else "changed"
                    continue
                clip["kept"] = _kept(side, clip, info["rate_hz"])
                if clip["kept"] is None and silent[clip["key"]] == 1:
                    raise ValueError
    except (
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        IndexError,
        RecursionError,
        sqlite3.Error,
    ):
        raise _bad_format() from None
    return _Contents(digest, info, clips, skips, spectrum)


async def _ready(conn: AsyncConnection) -> bool:
    return bool(await refresh.existing(conn, "viewer_derived.clip_set"))


def _key(plan: str) -> str:
    """The name under which the loader keeps a recording of a harvest."""
    return f"encode(sha256(convert_to('recording:'||{plan}||':'||s.ordinal,'UTF8')),'hex')"


async def link(conn: AsyncConnection) -> None:
    """Say which recording each set belongs to. A recording that has gone keeps its set."""
    there = await refresh.existing(
        conn, "radio.recording", "radio.harvest_source", "radio.harvest_move"
    )
    if "radio.recording" not in there:
        return
    # A search copy made by "listen sync" has no harvest tables. There only the set's own name counts.
    source = "SELECT NULL::text AS source,NULL::int AS recording_id WHERE false"
    if "radio.harvest_source" in there:
        source = "SELECT source,recording_id FROM radio.harvest_source"
    # After a release move, the results of the new plan are kept under the name of the old one.
    moved = "SELECT NULL::text AS plan,NULL::text AS original,NULL::text AS previous WHERE false"
    if "radio.harvest_move" in there and await refresh._value(
        conn, "SELECT has_table_privilege('radio.harvest_move','SELECT')"
    ):
        moved = ACCEPTED_ROOTS
    # The name in the set comes first. "published" still says whose results are shown.
    for table, own in (("clip_set", "s.uid"), ("original_removed", "NULL::uuid")):
        await conn.execute(
            f"""WITH moved AS ({moved}), names AS (
                SELECT s.plan,s.ordinal,{own} AS own,{_key("coalesce(m.original,s.plan)")} AS source
                FROM viewer_derived.{table} s LEFT JOIN moved m USING(plan)),
            now AS (SELECT n.plan,n.ordinal,min(r.uid::text)::uuid AS uid,
                    n.plan NOT IN (SELECT previous FROM moved) AND count(r.uid)>0 AS published,
                    min(o.uid::text)::uuid AS own FROM names n
                LEFT JOIN radio.recording o ON o.uid=n.own
                LEFT JOIN ({source}) h USING(source)
                LEFT JOIN radio.recording r ON r.id=h.recording_id GROUP BY 1,2)
            UPDATE viewer_derived.{table} s
            SET recording=coalesce(n.own,n.uid,s.recording),published=n.published FROM now n
            WHERE n.plan=s.plan AND n.ordinal=s.ordinal AND (s.recording,s.published)
                IS DISTINCT FROM (coalesce(n.own,n.uid,s.recording),n.published)""".encode()
        )


_COLUMNS = (
    *("key", "first", "samples", "centre_hz", "width_hz", "rate_hz", "stored", "scale", "start"),
    *("kept", "bytes", "sha256", "meta_sha256", "state", "seen"),
)


async def _write(db: Database, seal: _Seal, contents: _Contents | str) -> None:
    async with refresh.writing(db) as conn:
        await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK,))
        values: dict[str, Any] = {
            "plan": seal.plan,
            "ordinal": seal.ordinal,
            "attempt": seal.attempt,
            "stamp": seal.stamp,
            "sealed": seal.sealed,
        }
        if isinstance(contents, str):
            # The same manifest with another time, or a set that is back. Its files need a look.
            await conn.execute(
                """UPDATE viewer_derived.clip_set SET stamp=%(stamp)s,attempt=%(attempt)s,
                    sealed=%(sealed)s,state='available',looked=NULL,refused=NULL,refused_stamp=NULL,
                    retry=NULL WHERE plan=%(plan)s AND ordinal=%(ordinal)s AND seal=%(seal)s""",
                {**values, "seal": contents},
            )
            return
        newer = await refresh._value(
            conn,
            """SELECT attempt>%s OR attempt=%s AND stamp=%s FROM viewer_derived.clip_set
            WHERE plan=%s AND ordinal=%s""",
            (seal.attempt, seal.attempt, seal.stamp, seal.plan, seal.ordinal),
        )
        if newer:  # another worker was faster
            return
        number = await refresh._value(
            conn,
            """INSERT INTO viewer_derived.clip_set(plan,ordinal,uid,attempt,seal,sealed,stamp,start,
                centre_hz,rate_hz,samples,clips,longest,state,looked)
            VALUES(%(plan)s,%(ordinal)s,%(uid)s,%(attempt)s,%(seal)s,%(sealed)s,%(stamp)s,%(start)s,
                %(centre_hz)s,%(rate_hz)s,%(samples)s,%(clips)s,%(longest)s,'available',now())
            ON CONFLICT(plan,ordinal) DO UPDATE SET uid=excluded.uid,attempt=excluded.attempt,seal=excluded.seal,
                sealed=excluded.sealed,stamp=excluded.stamp,start=excluded.start,
                centre_hz=excluded.centre_hz,rate_hz=excluded.rate_hz,samples=excluded.samples,
                clips=excluded.clips,longest=excluded.longest,state=excluded.state,
                looked=excluded.looked,refused=NULL,refused_stamp=NULL,retry=NULL RETURNING id""",
            {
                **values,
                **contents.info,
                "seal": contents.seal,
                "clips": len(contents.clips),
                "longest": max((clip["samples"] for clip in contents.clips), default=0),
            },
        )
        for table in ("clip", "clip_skip", "spectrum"):
            await conn.execute(
                f"DELETE FROM viewer_derived.{table} WHERE set_id=%s".encode(), (number,)
            )
        async with conn.cursor().copy(
            f"COPY viewer_derived.clip(set_id,{','.join(_COLUMNS)}) FROM STDIN".encode()
        ) as copy:
            for clip in contents.clips:
                await copy.write_row((number, *(clip[name] for name in _COLUMNS)))
        async with conn.cursor().copy("COPY viewer_derived.clip_skip FROM STDIN") as copy:
            for skip in contents.skips:
                await copy.write_row((number, *skip))
        await conn.execute(
            """INSERT INTO viewer_derived.spectrum VALUES(%(set)s,%(low_hz)s,%(high_hz)s,%(seconds)s,
                %(levels)s,%(finest_hz)s,%(finest_seconds)s,%(bytes)s,%(sha256)s,%(index_bytes)s,
                %(index_sha256)s,%(state)s,%(seen)s)""",
            {**contents.spectrum, "set": number, "levels": Jsonb(contents.spectrum["levels"])},
        )
        await link(conn)


async def _refuse(db: Database, seal: _Seal, problem: Problem) -> None:
    """Note a set that cannot be used. What an earlier manifest gave stays, but is not trusted."""
    code = files._code(problem)
    print(f"viewer clips: a set was not read ({code})", file=sys.stderr, flush=True)
    async with refresh.writing(db) as conn:
        await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK,))
        await conn.execute(
            """INSERT INTO viewer_derived.clip_set AS s(plan,ordinal,refused,refused_stamp,retry)
            VALUES(%(plan)s,%(ordinal)s,%(code)s,%(stamp)s,now()+interval '10 minutes')
            ON CONFLICT(plan,ordinal) DO UPDATE SET refused=excluded.refused,
                refused_stamp=excluded.refused_stamp,retry=excluded.retry,
                state=CASE WHEN s.attempt=%(attempt)s THEN 'changed' ELSE s.state END""",
            {
                "plan": seal.plan,
                "ordinal": seal.ordinal,
                "code": code,
                "stamp": seal.stamp,
                "attempt": seal.attempt,
            },
        )
        await link(conn)


async def _due(db: Database, found: dict[tuple[str, int], _Seal]) -> list[tuple[_Seal, str | None]]:
    """The sets to read, newest first, each with the manifest it had. Sets that have gone are noted."""
    async with refresh.writing(db) as conn:
        await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK,))
        rows = await (
            await conn.execute(
                """SELECT plan,ordinal,attempt,stamp,seal,state,refused_stamp,retry<=now()
                FROM viewer_derived.clip_set"""
            )
        ).fetchall()
        known = {(row[0], row[1]): row[2:] for row in rows}
        gone, over, due = [], [], []
        for place, (attempt, _, _, state, refused, _) in known.items():
            seal = found.get(place)
            if attempt is not None and (seal is None or seal.attempt < attempt):
                found.pop(place, None)
                if state != "missing":
                    gone.append(place)
            if refused and (seal is None or seal.stamp != refused):
                over.append(place)
        for place, seal in found.items():
            attempt, stamp, digest, state, refused, again = known.get(place, (None,) * 6)
            if seal.stamp == refused and not again:
                continue
            if seal.stamp != stamp or state != "available":
                due.append((seal, digest if attempt == seal.attempt else None))
        for places, statement in (
            (gone, "UPDATE viewer_derived.clip_set s SET state='missing' FROM {}"),
            (
                over,
                """UPDATE viewer_derived.clip_set s
                SET refused=NULL,refused_stamp=NULL,retry=NULL FROM {}""",
            ),
        ):
            await conn.execute(
                f"""{statement.format("unnest(%s::text[],%s::int[]) g(plan,ordinal)")}
                WHERE s.plan=g.plan AND s.ordinal=g.ordinal""".encode(),
                ([plan for plan, _ in places], [ordinal for _, ordinal in places]),
            )
        # A set that was never read and is not there any more has nothing to report.
        await conn.execute(
            "DELETE FROM viewer_derived.clip_set WHERE attempt IS NULL AND refused IS NULL"
        )
        await link(conn)
    return sorted(due, key=lambda one: one[0].sealed, reverse=True)


async def _removed(db: Database, root: Path) -> None:
    """Read the list of originals that were removed. Without the file, the last list stays."""

    def read(step: Step) -> bytes:
        data = bytearray()
        files._scan(root, ("removed.json",), files.MOST_MANIFEST, step, data.extend)
        return bytes(data)

    try:
        listed = json.loads(await _lane.run(read))
        # Another layout must not pass for an empty list.
        if not all(_DIGEST.fullmatch(plan) for plan in listed):
            raise ValueError
        rows = sorted(
            {
                (plan, _whole(ordinal, 1))
                for plan, ordinals in listed.items()
                for ordinal in ordinals
                if ordinal < 1 << 31
            }
        )
    except Problem as problem:
        if _gone(problem):
            return
        raise
    except ValueError, TypeError, AttributeError, RecursionError:
        print("viewer clips: the list of removed originals is not valid", file=sys.stderr)
        return
    values = {"plans": [plan for plan, _ in rows], "ordinals": [ordinal for _, ordinal in rows]}
    given = "unnest(%(plans)s::text[],%(ordinals)s::int[]) g(plan,ordinal)"
    async with refresh.writing(db) as conn:
        await conn.execute(
            f"""DELETE FROM viewer_derived.original_removed s WHERE NOT EXISTS(
            SELECT FROM {given} WHERE g.plan=s.plan AND g.ordinal=s.ordinal)""".encode(),
            values,
        )
        await conn.execute(
            f"""INSERT INTO viewer_derived.original_removed(plan,ordinal) SELECT * FROM {given}
            ON CONFLICT DO NOTHING""".encode(),
            values,
        )
        await link(conn)


async def _look(db: Database, root: Path) -> bool:
    """Compare the files of the set that waits longest: daily, or hourly after a fault."""
    async with refresh.writing(db) as conn:
        row = await (
            await conn.execute(
                """SELECT s.id,s.plan,s.ordinal,s.attempt,s.stamp,s.sealed,s.seal
                FROM viewer_derived.clip_set s WHERE s.state='available' AND (s.looked IS NULL
                    OR s.looked<now()-interval '1 day' OR s.looked<now()-interval '1 hour' AND (
                        EXISTS(SELECT FROM viewer_derived.clip c WHERE c.set_id=s.id AND c.state<>'available')
                        OR EXISTS(SELECT FROM viewer_derived.spectrum p WHERE p.set_id=s.id
                            AND p.state<>'available')))
                ORDER BY s.looked NULLS FIRST,s.id LIMIT 1"""
            )
        ).fetchone()
        if not row:
            return False
        number, *place, digest = row
        seal = _Seal(*place)
        names = ("key", "bytes", "sha256", "meta_sha256", "state", "seen")
        rows = await conn.execute(
            f"SELECT {','.join(names)} FROM viewer_derived.clip WHERE set_id=%s".encode(), (number,)
        )
        clips = [dict(zip(names, one, strict=True)) for one in await rows.fetchall()]
        names = ("bytes", "sha256", "index_bytes", "index_sha256", "state", "seen")
        rows = await conn.execute(
            f"SELECT {','.join(names)} FROM viewer_derived.spectrum WHERE set_id=%s".encode(),
            (number,),
        )
        [spectrum] = [dict(zip(names, one, strict=True)) for one in await rows.fetchall()]

    def compare(step: Step) -> tuple[list[tuple[str, str, int]], tuple[str, int]]:
        folder = (*seal.folder, "clips")
        listing = _files(root, folder, step)
        changed = []
        for clip in clips:
            now = _compare(
                root, folder, _clip_files(clip), listing, seal.sealed, clip["seen"], step
            )
            if now != (clip["state"], clip["seen"]):
                changed.append((clip["key"], *now))
        folder = (*seal.folder, "spectrum")
        listing = _files(root, folder, step)
        wanted = _spectrum_files(spectrum)
        return changed, _compare(root, folder, wanted, listing, seal.sealed, spectrum["seen"], step)

    changed, picture = await _lane.run(compare)
    async with refresh.writing(db) as conn:
        await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK,))
        same = await refresh._value(
            conn, "SELECT seal=%s FROM viewer_derived.clip_set WHERE id=%s", (digest, number)
        )
        if not same:  # a newer set came in between
            return True
        await conn.execute(
            """UPDATE viewer_derived.clip c SET state=g.state,seen=g.seen
            FROM unnest(%s::text[],%s::text[],%s::bigint[]) g(key,state,seen)
            WHERE c.set_id=%s AND c.key=g.key""",
            (*([one[n] for one in changed] for n in range(3)), number),
        )
        # The places without silence come from a sidecar that could not be read. Read the set again.
        await conn.execute(
            """UPDATE viewer_derived.clip_set s SET seal=NULL,stamp=NULL WHERE s.id=%s AND EXISTS(
                SELECT FROM viewer_derived.clip c WHERE c.set_id=s.id AND c.state='available'
                    AND isempty(c.kept))""",
            (number,),
        )
        await conn.execute(
            """UPDATE viewer_derived.spectrum SET state=%s,seen=%s
            WHERE set_id=%s AND (state,seen) IS DISTINCT FROM (%s,%s)""",
            (*picture, number, *picture),
        )
        await conn.execute("UPDATE viewer_derived.clip_set SET looked=now() WHERE id=%s", (number,))
    return True


async def catch_up(db: Database, root: Path, seconds: float = _BUDGET) -> bool:
    """Bring the catalogue up to date for about so long. Return whether everything was read.

    When the share does not answer, nothing is known, so no entry changes.
    """
    end = time.monotonic() + seconds
    async with refresh.writing(db) as conn:
        if not await _ready(conn):
            return False
    try:
        await _removed(db, root)
        for seal, before in await _due(db, await _lane.run(lambda step: _walk(root, step))):
            if time.monotonic() >= end:
                return False
            try:
                contents = await _lane.run(lambda step: _read(root, seal, before, step))  # noqa: B023 - it ends in this round
            except Problem as problem:
                if problem.body["error"]["retry"]:
                    raise
                await _refuse(db, seal, problem)
                continue
            try:
                await _write(db, seal, contents)
            except psycopg.DataError, psycopg.IntegrityError:  # a value that no column can hold
                await _refuse(db, seal, _bad_format())
        while await _look(db, root):
            if time.monotonic() >= end:
                return False
    except Problem:  # /api/v1/health says what is wrong with the folder
        return False
    return True


@jobs.every(300)
async def _tick(db: Database) -> None:
    if jobs.settings and (root := jobs.settings.roots.get("clips")):
        refresh.beside("clips", lambda db: catch_up(db, root.folder), db)
