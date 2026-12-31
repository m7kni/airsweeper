"""Watch the shared harvest for loaded recordings and seal viewer media on a worker."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import sqlite3
import stat
import time
from collections import Counter
from compression import zstd
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any
from uuid import UUID

from airsweeper.harvest import cluster, leases, move_schema, progress, recording, replica
from airsweeper.sigmf import RecordingError, sync_folder
from airsweeper.viewer.content import ENCRYPTED
from airsweeper.viewer.media.hidden import Range

if TYPE_CHECKING:
    from psycopg import Connection

    from airsweeper.harvest.media_set import Item

_DIGEST = re.compile(r"[0-9a-f]{64}")
_NUMBER = re.compile(r"0|[1-9][0-9]{0,17}")


@dataclass(frozen=True, slots=True)
class Job:
    ordinal: int
    attempt: int
    uid: UUID
    recording: int
    start: datetime
    rate: int
    centre: int
    seconds: float
    capture: dict[str, Any] | None
    digest: str
    loaded: datetime


def _jobs(pg: Connection, plan: str, ordinal: int | None = None) -> list[Job]:
    # A release move keeps the loader's original source key, but the viewer
    # publishes the new plan. Wait for that move to commit before using its rows.
    moves = pg.execute("SELECT to_regclass('radio.harvest_move')").fetchone()
    roots = (
        move_schema.ACCEPTED_ROOTS
        if moves and moves[0]
        else "SELECT NULL::text AS plan,NULL::text AS original,NULL::text AS previous WHERE false"
    )
    rows = pg.execute(
        f"""WITH moved AS ({roots})
        SELECT j.ordinal,coalesce(j.artifact,j.attempt),r.uid,r.id,r.start,r.rate,r.centre_hz,
               r.seconds,r.setup->'capture',h.digest,j.loaded
        FROM radio.harvest_job j LEFT JOIN moved m USING(plan)
        JOIN radio.harvest_source h ON h.source=encode(sha256(convert_to(
            'recording:'||coalesce(m.original,j.plan)||':'||j.ordinal,'UTF8')),'hex')
        JOIN radio.recording r ON r.id=h.recording_id
        WHERE j.plan=%s AND j.state='done' AND j.loaded IS NOT NULL AND j.load_error IS NULL
          AND (m.plan IS NOT NULL OR j.digest=h.digest) AND {replica.TRUST}
          AND j.plan NOT IN (SELECT previous FROM moved)
          AND (%s::int IS NULL OR j.ordinal=%s) ORDER BY j.ordinal""".encode(),
        (plan, ordinal, ordinal),
    )
    return [Job(*row) for row in rows]


def _items(pg: Connection, rid: int) -> tuple[list[Item], list[Range]]:
    from airsweeper.harvest.media_set import Item

    # Read positions and policy markers only. No message bodies or identities.
    rows = pg.execute(
        f"""SELECT CASE e.kind WHEN 'call' THEN 'call' WHEN 'signal' THEN 'observation'
            ELSE 'message' END,
            coalesce(p.name,''),e.freq_hz,e.sample_start,e.t,e.seconds::float8,
            {ENCRYPTED},coalesce(e.frame_type,''),e.kind='call' OR e.checked='passed'
        FROM radio.event e LEFT JOIN radio.call c ON c.event_id=e.id
        LEFT JOIN radio.protocol p ON p.id=e.protocol_id
        WHERE e.recording_id=%s AND (e.kind='call' OR e.checked='passed' OR {ENCRYPTED})
        ORDER BY e.sample_start,e.id""".encode(),
        (rid,),
    )
    blocked = pg.execute(
        "SELECT first,stop FROM radio.metadata_range WHERE recording_id=%s", (rid,)
    )
    return [Item(*row) for row in rows], list(blocked)


def _dirs(root: Path, pattern: re.Pattern[str]):
    for path in root.iterdir():
        if pattern.fullmatch(path.name) and stat.S_ISDIR(path.lstat().st_mode):
            yield path


def _sealed(folder: Path) -> bool:
    try:
        info = (folder / "manifest.json").lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size > 0


def _used(root: Path) -> int:
    # Count all committed attempts, not just the one the viewer currently uses.
    return sum(
        path.lstat().st_size
        for plan in _dirs(root, _DIGEST)
        for job in _dirs(plan, _NUMBER)
        for attempt in _dirs(job, _NUMBER)
        if _sealed(attempt)
        for path in attempt.rglob("*")
        if stat.S_ISREG(path.lstat().st_mode)
    )


@contextmanager
def _pending(final: Path):
    # This reserved name is never visible to the importer. Rebuild this one set
    # after an abrupt stop, rather than trusting unsealed files or leaking scratch.
    folder = final.with_name(f".{final.name}.media-partial")
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(mode=0o700)
    try:
        yield folder
    finally:
        if folder.exists():
            shutil.rmtree(folder)


@contextmanager
def _input(cfg: dict[str, Any], entry: dict[str, Any], root: Path):
    progress.write(root / "input.jsonl", entry)
    staged = root / "result"
    staged.mkdir(mode=0o700)
    # The normal staging hook runs in a fresh child. Restore its environment
    # before this long-lived worker polls the queue or opens another recording.
    before = os.environ.copy()
    try:
        with recording.prepare(cfg, entry, staged) as local:
            # Built-in staging yields a read path. Legacy hooks keep the plan path.
            yield local if cfg.get("stage_dir") else None
    finally:
        os.environ.clear()
        os.environ.update(before)


def _stage(
    pg: Connection,
    cfg: dict[str, Any],
    output: Path,
    plan: str,
    job: Job,
    entry: dict[str, Any],
    budget: int,
    counts: Counter[str],
) -> None:
    from airsweeper.harvest.media_set import Limit, Source, build

    final = output / plan / str(job.ordinal) / str(job.attempt)
    if any(p.is_symlink() for p in (final, final.parent, final.parent.parent)):
        counts["partial"] += 1
        return
    if final.exists():
        counts["existing" if final.is_dir() and _sealed(final) else "partial"] += 1
        return
    if budget <= 0:
        counts["budget"] += 1
        return
    final.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    spool = Path(cfg["spool"])
    spool.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with (
            _pending(final) as folder,
            TemporaryDirectory(prefix="media-", dir=spool) as local,
        ):
            with _input(cfg, entry, Path(local)) as staged:
                parent_start = (
                    entry["parent_start"] if entry.get("timing") == "parent-only" else None
                )
                source = Source.open(
                    staged or Path(entry["metadata"]), job, parent_start=parent_start
                )
                items, blocked = _items(pg, job.recording)
                size, made = build(folder, plan, job, source, items, blocked, budget)
            if _jobs(pg, plan, job.ordinal) != [job] or final.exists():
                counts["changed"] += 1
                return
            folder.rename(final)
            counts["sets"] += 1
            counts["bytes"] += size
            counts.update(made)
    except Limit:
        counts["budget"] += 1
        return
    except (
        OSError,
        RecordingError,
        sqlite3.Error,
        ValueError,
        KeyError,
        TypeError,
        OverflowError,
        zstd.ZstdError,
        ImportError,
    ):
        counts["unreadable"] += 1
        return
    for parent in (final.parent, final.parent.parent, output):
        sync_folder(parent)


def _pass(settings: Path, output: Path, per_recording: int, total: int) -> Counter[str]:
    cfg = cluster.settings(settings)
    plan, entries = leases.read_plan(Path(cfg["plan"]), cfg["release"], discovery=True)
    if not output.is_dir():
        raise FileNotFoundError
    counts: Counter[str] = Counter(sets=0, clips=0, bytes=0, skipped=0)
    with os.fdopen(
        os.open(output / ".harvest-media.lock", os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600),
        "wb",
    ) as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            counts["busy"] += 1
            return counts
        used = _used(output)
        with cluster.connect(cfg) as pg:
            pg.execute("SET default_transaction_read_only=on; SET statement_timeout='60s'")
            if not pg.execute("SELECT to_regclass('radio.harvest_source')").fetchone()[0]:
                return counts  # the first load has not created the search copy yet
            jobs = _jobs(pg, plan)
            counts["recordings"] = len(jobs)
            for job in jobs:
                budget = min(per_recording, total - used - counts["bytes"])
                if 0 < job.ordinal <= len(entries):
                    _stage(pg, cfg, output, plan, job, entries[job.ordinal - 1], budget, counts)
                else:
                    counts["unreadable"] += 1
    return counts


def main(argv: list[str] | None = None) -> int:
    """Run one queue pass, or repeat it without printing private values."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("settings", type=Path, help="shared harvest node settings JSON file")
    parser.add_argument("output", type=Path, help="mounted viewer clips root")
    parser.add_argument("--recording-bytes", type=int, required=True, help="byte cap for a new set")
    parser.add_argument("--bytes", type=int, required=True, help="byte cap for sealed sets on disk")
    parser.add_argument("--watch", type=int, metavar="SECONDS", help="wait between queue passes")
    args = parser.parse_args(argv)
    if min(args.recording_bytes, args.bytes) < 1 or (args.watch is not None and args.watch < 1):
        parser.error("byte limits and watch interval must be positive")
    try:
        from psycopg import Error
    except ImportError:
        parser.exit(1, "Install airsweeper with the search extra to read the harvest queue.\n")
    with suppress(KeyboardInterrupt):
        while True:
            try:
                counts = _pass(
                    args.settings, args.output.absolute(), args.recording_bytes, args.bytes
                )
            except OSError, Error, ValueError, KeyError, TypeError:
                if args.watch is None:
                    parser.exit(1, "Cannot read the harvest queue or clips root.\n")
                counts = Counter(queue_unavailable=1)
            print(json.dumps(counts, sort_keys=True), flush=True)
            if args.watch is None:
                break
            time.sleep(args.watch)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
