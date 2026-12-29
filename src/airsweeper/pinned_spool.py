"""Durable local outbox for completed synthetic NFM transmissions.

One private folder per agent. The queue contains only local keys. Never acknowledge
an entry until the loader transaction commits. A crash in between repeats the same
source and event keys, not a new recording. Keep each original and its result.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import psycopg

from airsweeper import listen, listen_search, listen_store, sigmf
from airsweeper.listen.recordings import Cut
from airsweeper.sources.session import IQChunk
from airsweeper.synth.scene import write_scene


class Outbox:
    """Publish one sealed result per capture. The caller owns the single flushing loop."""

    def __init__(self, folder: Path) -> None:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = folder.lstat()
        if folder.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("the spool must be private")
        self.folder = folder.resolve()
        with closing(self._open()) as db:
            if db.execute("PRAGMA journal_mode=WAL").fetchone() != ("wal",):
                raise ValueError("the spool needs a local WAL database")
            db.execute(
                "CREATE TABLE IF NOT EXISTS pending (id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL)"
            )

    def _open(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.folder / "outbox.sqlite")
        db.execute("PRAGMA synchronous=FULL")
        return db

    def capture(self, chunk: IQChunk) -> None:
        """The synthetic source puts an entire transmission and its guards in each second."""
        start = datetime.now(UTC)
        name = uuid4().hex
        here = self.folder / name
        here.mkdir(mode=0o700)
        hz = chunk.config.centre_hz
        rate = chunk.config.rate_hz
        meta = write_scene(
            here, "capture", chunk.iq, hz, rate, format_="cf32_le", start=start.isoformat()
        )
        cut = Cut(
            here / meta.file,
            start,
            rate,
            hz,
            meta.usable_hz,
            meta.format,
            meta.full_scale,
            0,
            meta.samples,
            (),
            source_samples=meta.samples,
        )
        batch = listen.decode_channel(cut, hz, chunk.iq, "nfm", work=here)
        if not any(row.get("file") for row in batch.calls):
            raise ValueError("the synthetic transmission did not produce audio")
        for path in here.glob("*.mp3"):
            with path.open("rb") as audio:
                os.fsync(audio.fileno())
        with listen_store.run(here / "event.db", {}) as store:
            listen_store.save_batch(store, here, cut.recording(), name, asdict(batch))
        sigmf.sync_folder(here)
        sigmf.sync_folder(self.folder)
        with closing(self._open()) as db, db:
            db.execute("INSERT INTO pending(name) VALUES (?)", (name,))

    def flush(self, pg: psycopg.Connection, limit: int = 4) -> int:
        """Drain a bounded batch in order. A failed transaction stays at the front."""
        if pg.closed:
            raise psycopg.OperationalError("loader connection is closed")
        if not pg.autocommit or pg.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
            raise ValueError("the outbox needs its own transaction")
        with closing(self._open()) as db:
            pending = db.execute(
                "SELECT name FROM pending ORDER BY id LIMIT ?", (limit,)
            ).fetchall()
            for (name,) in pending:
                path = self.folder / UUID(name).hex / "event.db"
                with pg.transaction():
                    pg.execute(
                        "SET LOCAL search_path=radio,public; SET LOCAL TIME ZONE 'UTC'; SET LOCAL lock_timeout='2s'"
                    )
                    if pg.execute(
                        "SELECT to_regclass('radio.harvest_source') IS NOT NULL"
                    ).fetchone() == (True,):
                        owner = hashlib.sha256(f"pinned:{name}".encode()).hexdigest()
                        digest = hashlib.sha256(path.read_bytes()).hexdigest()
                        counts = listen_search.sync(
                            pg, path, owner=owner, part="events", digest=digest
                        )
                    else:
                        counts = listen_search.sync(pg, path)
                    if counts[1]:
                        pg.execute("NOTIFY airsweeper_pinned")
                with db:
                    db.execute("DELETE FROM pending WHERE name=?", (name,))
        return len(pending)
