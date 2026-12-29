"""The results store: one SQLite file in WAL mode. Only analyse and record write to it."""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import stat
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
from typing import Any

from airsweeper.detectors.artefact import CLIPPED
from airsweeper.model import Candidate, Finding, Measurements
from airsweeper.naming import Named
from airsweeper.sigmf import Meta, RecordingError, known_loss

SCHEMA = 4
CHANGES = {  # what brings a catalogue to each version from the one before
    2: (
        "ALTER TABLE observation ADD COLUMN found TEXT",
        "ALTER TABLE observation ADD COLUMN basis TEXT",
    ),
    3: ("ALTER TABLE signal ADD COLUMN suspect TEXT",),
    4: ("CREATE INDEX IF NOT EXISTS content_observation ON content(observation)",),
}
ATTEMPTS = 3


@dataclass(frozen=True, slots=True)
class Observed:
    candidate: Candidate
    named: Named
    measurements: Measurements | None
    findings: tuple[Finding, ...]
    examined: bool
    inside: bool = False
    possible_overload: bool = False


@dataclass(frozen=True, slots=True)
class Analysis:
    code_version: str
    survey_version: int
    took_s: float
    floor_db: float
    clip: float
    not_examined: int
    turned_off: tuple[str, ...]
    observations: tuple[Observed, ...]
    errors: tuple[str, ...] = ()  # "detector: what went wrong", each once
    dropped: int | None = None
    gaps: tuple[tuple[int, int], ...] = ()
    skipped_runs: int = 0


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def start_utc(value: str) -> str | None:
    """Sort key for a capture time. Treat times without an offset as UTC."""
    try:
        at = datetime.fromisoformat(value)
        at = at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)
    except ValueError, OverflowError:
        return None
    return at.isoformat(timespec="microseconds").removesuffix("+00:00") + "Z"


def to_json(value: Measurements | Mapping[str, Any]) -> str:
    raw = asdict(value) if isinstance(value, Measurements) else dict(value)
    return json.dumps(
        {
            k: sorted(v) if isinstance(v, frozenset) else round(v, 4) if isinstance(v, float) else v
            for k, v in raw.items()
        }
    )


def _prepare_files(path: Path) -> None:
    # SQLite takes the sidecar modes from the main file. Never open and close
    # an existing inode here: that drops this process's SQLite record locks.
    with suppress(FileExistsError):
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600))
    for target in (path, Path(f"{path}-wal"), Path(f"{path}-shm"), Path(f"{path}-journal")):
        try:
            info = target.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("catalogue needs regular files without links")
            if info.st_uid == os.geteuid() and info.st_mode & 0o077:
                target.chmod(info.st_mode & 0o600, follow_symlinks=False)
        except FileNotFoundError:
            # Another connection can remove its sidecars as it closes.
            if target == path:
                raise


class Catalogue:
    def __init__(self, path: Path, readonly: bool = False) -> None:
        if readonly:
            self.db = sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True, timeout=30)
        else:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            # The WAL switch cannot run inside the migration transaction. Lock a
            # separate inode so closing it cannot release SQLite's record locks.
            sidecar = path.with_name("." + path.name + ".open")
            flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW
            with os.fdopen(os.open(sidecar, flags, 0o600), "r+b") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                _prepare_files(path)
                self.db = sqlite3.connect(
                    f"{path.absolute().as_uri()}?mode=rw",
                    uri=True,
                    timeout=60,
                    isolation_level=None,
                )
                self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA foreign_keys=ON")
            self._migrate()
        # Retention queries also run against old rows before the analyser adopts their sidecars.
        self.db.create_function("start_utc", 1, start_utc, deterministic=True)
        self.db.row_factory = sqlite3.Row

    def close(self) -> None:
        self.db.close()

    def _migrate(self) -> None:
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA:
            raise RuntimeError("the catalogue was made by a newer airsweeper")
        if version == 0:
            script = (files("airsweeper") / "schema.sql").read_text("utf-8")
            with self.transaction():
                if self.db.execute("PRAGMA user_version").fetchone()[0] == 0:
                    for statement in script.split(";\n"):
                        if statement.strip():
                            self.db.execute(statement)
                    self.db.execute(f"PRAGMA user_version={SCHEMA}")
        elif version < SCHEMA:
            with self.transaction():  # another process may have done it by now
                version = self.db.execute("PRAGMA user_version").fetchone()[0]
                for number in range(version + 1, SCHEMA + 1):
                    for statement in CHANGES[number]:
                        self.db.execute(statement)
                self.db.execute(f"PRAGMA user_version={SCHEMA}")

    @contextmanager
    def transaction(self) -> Generator[None]:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    # passes and recordings

    def radio(self, label: str, driver: str) -> int:
        self.db.execute(
            "INSERT INTO radio(label, driver) VALUES (?, ?) ON CONFLICT(label) DO UPDATE SET"
            " driver = CASE WHEN excluded.driver = 'file' THEN driver ELSE excluded.driver END",
            (label, driver),
        )
        return self.db.execute("SELECT id FROM radio WHERE label = ?", (label,)).fetchone()[0]

    def open_pass(self, name: str, settings: str) -> int:
        """The unfinished pass with this name and these settings, or a new one."""
        with self.transaction():
            row = self.db.execute(
                "SELECT id FROM pass WHERE name = ? AND settings = ? AND finished IS NULL",
                (name, settings),
            ).fetchone()
            if row:
                return row[0]
            done = self.db.execute(
                "INSERT INTO pass(name, settings, started) VALUES (?, ?, ?)",
                (name, settings, now()),
            )
            assert done.lastrowid is not None
            return done.lastrowid

    def finish_pass(self, pass_id: int) -> None:
        self.db.execute("UPDATE pass SET finished = ? WHERE id = ?", (now(), pass_id))

    def recorded(self, pass_id: int) -> set[tuple[str, int, int, int]]:
        rows = self.db.execute(
            "SELECT radio.label, centre_hz, visit, part FROM recording"
            " JOIN radio ON radio.id = recording.radio WHERE pass = ?",
            (pass_id,),
        )
        return {tuple(row) for row in rows}

    def add_recording(
        self,
        meta: Meta,
        size: int,
        driver: str = "file",
        pass_id: int | None = None,
        surveyed: bool = True,
    ) -> int:
        """Add or correct the row of a recording, to match its metadata file.

        An archived recording has been prepared, unless it came from another data folder without its survey.
        """
        start = start_utc(meta.start)
        if start is None:
            raise RecordingError(f"{meta.name}: invalid capture start")
        prepared = bool(meta.frames) and surveyed
        state = "removed" if meta.removed else "prepared" if prepared else "ready"
        radio = self.radio(meta.radio, driver)
        with self.transaction():
            row = self.db.execute(
                "SELECT id, state FROM recording WHERE name = ?", (meta.name,)
            ).fetchone()
            if row:
                keep = state == "prepared" and row["state"] in ("examining", "done", "failed")
                self.db.execute(
                    "UPDATE recording SET start = ?, format = ?, scale = ?, bytes = ?, state = ?, dropped = ?"
                    " WHERE id = ?",
                    (
                        start,
                        meta.format,
                        meta.scale,
                        size,
                        row["state"] if keep else state,
                        known_loss(meta),
                        row["id"],
                    ),
                )
                return row["id"]
            done = self.db.execute(
                "INSERT INTO recording(name, radio, pass, centre_hz, rate_hz, usable_hz, start,"
                " seconds, format, gain, dropped, state, bytes, synthetic, scale, visit, part)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    meta.name,
                    radio,
                    pass_id,
                    meta.centre_hz,
                    meta.rate_hz,
                    meta.usable_hz or round(0.8 * meta.rate_hz),
                    start,
                    meta.seconds,
                    meta.format,
                    meta.gain,
                    known_loss(meta),
                    state,
                    size,
                    int(meta.synthetic),
                    meta.scale,
                    meta.visit,
                    meta.part,
                ),
            )
            assert done.lastrowid is not None
            return done.lastrowid

    def claim(self, state: str, running: str) -> sqlite3.Row | None:
        """Take the oldest recording in a state. Only one analyse process runs, so this cannot race."""
        row = self.db.execute(
            "SELECT * FROM recording WHERE state = ? ORDER BY start, id LIMIT 1", (state,)
        ).fetchone()
        if row:
            self.db.execute("UPDATE recording SET state = ? WHERE id = ?", (running, row["id"]))
        return row

    def count(self, state: str, radio: str | None = None) -> int:
        return self.db.execute(
            "SELECT count(*) FROM recording JOIN radio ON radio.id = recording.radio"
            " WHERE state = ? AND (? IS NULL OR label = ?)",
            (state, radio, radio),
        ).fetchone()[0]

    def set_state(self, recording: int, state: str) -> None:
        self.db.execute(
            "UPDATE recording SET state = ?, attempts = 0, error = NULL WHERE id = ?",
            (state, recording),
        )

    def failed(self, recording: int, back_to: str, error: str) -> bool:
        """Count a failure. True when the recording is given up."""
        self.db.execute(
            "UPDATE recording SET attempts = attempts + 1, error = ?,"
            " state = CASE WHEN attempts + 1 >= ? THEN 'failed' ELSE ? END WHERE id = ?",
            (error, ATTEMPTS, back_to, recording),
        )
        row = self.db.execute("SELECT state FROM recording WHERE id = ?", (recording,)).fetchone()
        return row["state"] == "failed"

    def put_back_running(self) -> None:
        self.db.execute("UPDATE recording SET state = 'ready' WHERE state = 'preparing'")
        self.db.execute("UPDATE recording SET state = 'prepared' WHERE state = 'examining'")

    def status(self, part: str, state: str, detail: str = "") -> None:
        self.db.execute(
            "INSERT INTO status VALUES (?, ?, ?, ?) ON CONFLICT(part) DO UPDATE SET"
            " state = excluded.state, detail = excluded.detail, updated = excluded.updated",
            (part, state, detail, now()),
        )

    # results

    def store(self, recording: int, analysis: Analysis, *, recompute: bool = True) -> None:
        """Replace a recording's results atomically. The analyser can defer rebuilding signals."""
        from airsweeper import merge

        with self.transaction():
            self.db.execute("DELETE FROM observation WHERE recording = ?", (recording,))
            self.db.execute("DELETE FROM analysis WHERE recording = ?", (recording,))
            self.db.execute(
                "INSERT INTO analysis VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    recording,
                    analysis.code_version,
                    analysis.survey_version,
                    now(),
                    analysis.took_s,
                    analysis.floor_db,
                    analysis.clip,
                    analysis.not_examined,
                    json.dumps(analysis.turned_off),
                    json.dumps(analysis.errors),
                ),
            )
            for item in analysis.observations:
                self._observation(recording, item)
            if recompute:
                merge.recompute(self.db)
            self.db.execute(
                "UPDATE recording SET state = 'done', attempts = 0, error = NULL WHERE id = ?",
                (recording,),
            )

    def observations(self, signal: int) -> list[sqlite3.Row]:
        """The latest visits, including capture warnings for older catalogues."""
        return self.rows(
            """SELECT o.*, r.name AS recording_name, r.start, r.seconds, r.state, q.label AS radio,
                r.rate_hz, r.gain, r.dropped, r.error, a.clip, a.turned_off, a.errors,
                a.clip > ? AND o.type IS NOT 'overload' AS possible_overload
            FROM observation o JOIN recording r ON r.id = o.recording
            JOIN radio q ON q.id = r.radio LEFT JOIN analysis a ON a.recording = r.id
            WHERE o.signal = ? ORDER BY r.start DESC LIMIT 200""",
            (CLIPPED, signal),
        )

    def _observation(self, recording: int, item: Observed) -> None:
        c, named = item.candidate, item.named
        spans = [[round(s.start, 4), round(s.stop, 4)] for s in c.spans]
        done = self.db.execute(
            "INSERT INTO observation(recording, low_hz, high_hz, centre_hz, snr_db, peak_db, duty,"
            " bursts, type, certainty, disputed, hint, examined, inside, capped, measurements,"
            " teeth, spans, found, basis) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                recording,
                c.low_hz,
                c.high_hz,
                c.centre_hz,
                c.snr_db,
                c.peak_db,
                c.duty,
                len(spans),
                named.type,
                int(named.certainty),
                int(named.disputed),
                named.hint,
                int(item.examined),
                int(item.inside),
                int(named.capped),
                to_json(item.measurements) if item.measurements else None,
                json.dumps(c.teeth) if c.teeth else None,
                json.dumps(spans),
                c.origin,
                named.basis,
            ),
        )
        for finding in item.findings:
            e = finding.evidence
            self.db.execute(
                "INSERT INTO evidence(observation, detector, version, type, certainty, score,"
                " facts, error) VALUES (?,?,?,?,?,?,?,?)",
                (
                    done.lastrowid,
                    finding.detector,
                    finding.version,
                    e.type if e else None,
                    int(e.certainty) if e else None,
                    e.score if e else None,
                    to_json(e.facts) if e else "{}",
                    finding.error,
                ),
            )
            if e:
                self.db.executemany(
                    "INSERT INTO content VALUES (?, ?, ?)",
                    [(done.lastrowid, finding.detector, text) for text in e.content],
                )

    def rows(self, query: str, values: Sequence[Any] = ()) -> list[sqlite3.Row]:
        return self.db.execute(query, values).fetchall()
