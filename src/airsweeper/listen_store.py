"""Private offline listen results. No import from the survey, detectors or web server."""

import argparse
import csv
import fcntl
import hashlib
import json
import math
import os
import sqlite3
import stat
import subprocess
import sys
from collections.abc import Generator, Iterable, Iterator, Sequence
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TextIO

from airsweeper import listen_pages
from airsweeper.listen_metadata import names_radio, normalise, same_dmr_report, weak_protection


def _stamp(value: str) -> str:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError("time needs a UTC offset")
    return dt.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _key(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, allow_nan=False).encode()).hexdigest()


def page_identity(fields: dict) -> str:
    """Exclude signal measurements, timing estimates and session-specific duplicate flags."""
    return _key(
        *(
            fields.get(k)
            for k in (
                "speed",
                "levels",
                "routing",
                "address",
                "function",
                "service",
                "type",
                "text",
            )
        )
    )


def check_private(path: Path, *, immutable: bool = False) -> None:
    """Check private paths and reject a non-empty WAL for an immutable snapshot."""
    wal = Path(str(path) + "-wal")
    for p in [path.parent, path, Path(str(path) + "-shm"), wal]:
        try:
            info = p.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("listen needs a private database and folder")
        # SQLite ignores the WAL in immutable mode, even for committed rows.
        if immutable and p == wal and info.st_size:
            raise ValueError(
                f"{path}: non-empty WAL. Close all connections cleanly or use a SQLite backup."
            )


def _open(
    path: Path, *, read_only: bool = False, allow_feed: bool = False, immutable: bool = False
) -> sqlite3.Connection:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    check_private(path, immutable=immutable)
    if read_only:
        return _connect(path, read_only=True, allow_feed=allow_feed, immutable=immutable)
    # Serialise the first WAL change too. SQLite cannot change journal
    # mode inside a transaction, and simultaneous first opens can race it.
    # POSIX closes release every record lock this process owns on that inode.
    # Never close a second handle to a database that SQLite already has open.
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW
    sidecar = path.with_name("." + path.name + ".open")
    with os.fdopen(os.open(sidecar, flags, 0o600), "r+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not path.exists():
            os.close(os.open(path, flags | os.O_EXCL, 0o600))
        return _connect(path, read_only=False)


class MissingObservations(ValueError):
    """A local catalogue must be loaded again from the original results."""

    def __init__(self):
        super().__init__("missing call observations; reload results into a new listen database")


# A cross-copy decision changes the current publication state, not the original
# observation. Keep its audio reference and fields so a reload can restore them.
WITHHOLD = """UPDATE calls SET encrypted=1,status='encrypted-skip'"""
RESTORE = """UPDATE calls SET encrypted=o.encrypted,
    status=coalesce(json_extract(calls.fields,'$.status'),
        CASE WHEN o.available THEN 'audio' ELSE 'unknown' END)
    FROM call_observations o WHERE o.call=calls.id AND NOT o.restricted
    AND (calls.encrypted IS NOT o.encrypted OR calls.status='encrypted-skip')"""
REPLACE_CALL = f"""CREATE TRIGGER replace_call AFTER UPDATE OF run ON calls BEGIN
                {WITHHOLD} WHERE id=new.id AND old.encrypted AND new.mp3 IS NOT NULL
                    AND EXISTS(SELECT 1 FROM call_observations WHERE call=new.id AND NOT encrypted);
                UPDATE call_observations SET encrypted=new.encrypted,
                    available=new.mp3 IS NOT NULL AND NOT new.encrypted,restricted=new.encrypted
                    WHERE call=new.id;
                END"""


def require_observations(db, *, initialise=False):
    """Reject incomplete stores before the writer changes any source rows."""
    columns = {row[1] for row in db.execute("PRAGMA table_info(call_observations)")}
    if not columns and initialise and not db.execute("SELECT 1 FROM calls LIMIT 1").fetchone():
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE call_observations(
                call INTEGER PRIMARY KEY REFERENCES calls ON DELETE CASCADE ON UPDATE CASCADE,
                encrypted INTEGER NOT NULL CHECK(encrypted IN (0,1)),
                available INTEGER NOT NULL CHECK(available IN (0,1)),
                restricted INTEGER NOT NULL CHECK(restricted IN (0,1)))""")
            db.execute("""CREATE TRIGGER observe_call AFTER INSERT ON calls BEGIN
                INSERT INTO call_observations VALUES(new.id,new.encrypted,
                    new.mp3 IS NOT NULL AND NOT new.encrypted,new.encrypted);
                END""")
            # Only the source UPSERT assigns run. A regroup never fires this trigger.
            db.execute(REPLACE_CALL)
        return
    if (
        not {"call", "encrypted", "available", "restricted"} <= columns
        or db.execute("""
            SELECT 1 FROM calls c LEFT JOIN call_observations o ON c.id=o.call
            WHERE o.encrypted IS NULL OR o.available IS NULL LIMIT 1""").fetchone()
    ):
        raise MissingObservations
    trigger = db.execute(
        "SELECT sql FROM sqlite_schema WHERE type='trigger' AND name='replace_call'"
    ).fetchone()
    if trigger is None or trigger[0] != REPLACE_CALL:
        # Older stores carry the destructive WITHHOLD SQL in their persisted
        # trigger. Upgrade it before accepting any replacement write.
        def upgrade():
            db.execute("DROP TRIGGER IF EXISTS replace_call")
            db.execute(REPLACE_CALL)

        if db.in_transaction:
            upgrade()
        else:
            with db:
                db.execute("BEGIN IMMEDIATE")
                upgrade()


def _connect(
    path: Path, *, read_only: bool, allow_feed: bool = False, immutable: bool = False
) -> sqlite3.Connection:
    db = sqlite3.connect(
        path.absolute().as_uri()
        + ("?immutable=1" if immutable else "?mode=ro" if read_only else "?mode=rw"),
        uri=True,
        timeout=20,
    )
    try:
        db.row_factory = sqlite3.Row
        db.execute("pragma foreign_keys=on")
        v = db.execute("pragma user_version").fetchone()[0]
        if (
            read_only
            and allow_feed
            and v == 1
            and db.execute(
                "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='feed'"
            ).fetchone()
        ):
            listen_pages.register(db, feed=True)
            return db
        if v == 0 and not read_only:
            if db.execute("select 1 from sqlite_schema where type='table'").fetchone():
                raise ValueError("not a listen database")
            db.execute("pragma journal_mode=wal")
            db.executescript(Path(__file__).with_name("listen_store.sql").read_text())
        elif (
            v not in (1, 2)
            or not db.execute("select 1 from sqlite_schema where name='latest_messages'").fetchone()
        ):
            raise ValueError("unsupported listen database")
        if not read_only:
            require_observations(db, initialise=True)
            db.execute("""CREATE TABLE IF NOT EXISTS recording_identity(
               uid TEXT PRIMARY KEY, recording INTEGER UNIQUE REFERENCES recordings ON DELETE CASCADE, location TEXT NOT NULL)""")
            db.execute("CREATE INDEX IF NOT EXISTS position_call ON positions(call)")
            db.execute(
                "CREATE INDEX IF NOT EXISTS message_link ON messages(recording, frequency_hz, utc)"
            )

        if not read_only and v < 2:
            if v == 1:
                # Version one indexed inserts only. Repair edits and deletions
                # under the open lock before the upgrade marks this store as v2.
                with db:
                    db.execute("INSERT INTO search(search) VALUES('rebuild')")
            db.executescript(Path(__file__).with_name("listen_observations.sql").read_text())
        if (
            not read_only
            and not db.execute(
                "select 1 from sqlite_schema where type='view' and name='position_matches'"
            ).fetchone()
        ):
            _install_links(db)
        if not read_only and any(
            row["from"] == "copy_of" and row["on_delete"] == "CASCADE"
            for row in db.execute("PRAGMA foreign_key_list(conversation_members)")
        ):
            from airsweeper.listen_conversations import upgrade_members

            upgrade_members(db)
        if read_only:
            listen_pages.register(db)
        return db
    except BaseException:
        db.close()
        raise


def _install_links(db: sqlite3.Connection) -> None:
    """An event can arrive before, after or between matching voice calls."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE VIEW position_matches AS
            SELECT m.id AS message,(SELECT CASE WHEN count(*)=1 THEN min(c.id) END
              FROM calls c WHERE c.recording=m.recording AND c.frequency_hz=m.frequency_hz
              AND c.encrypted=0 AND c.mp3 IS NOT NULL AND c.utc<=m.utc
              AND julianday(c.utc)+c.seconds/86400.0>=julianday(m.utc)) AS matched
            FROM messages m""")
        update = "UPDATE positions SET call=(SELECT matched FROM position_matches WHERE message=positions.message)"
        db.execute(update)
        for operation, aliases in (
            ("INSERT", ("new",)),
            ("UPDATE", ("old", "new")),
            ("DELETE", ("old",)),
        ):
            scope = " OR ".join(
                f"(recording={alias}.recording AND frequency_hz={alias}.frequency_hz AND {alias}.mp3 IS NOT NULL AND utc>={alias}.utc AND julianday(utc)<=julianday({alias}.utc)+{alias}.seconds/86400.0)"
                for alias in aliases
            )
            db.execute(f"""CREATE TRIGGER relink_{operation} AFTER {operation} ON calls BEGIN
                 {update} WHERE message IN (SELECT id FROM messages WHERE {scope});
                 END""")


@contextmanager
def run(
    path: Path, settings: dict, program: str = "listen"
) -> Generator[tuple[sqlite3.Connection, int]]:
    with closing(_open(path)) as db:
        with db:
            version = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
            ident = db.execute(
                "INSERT INTO runs(program,version,settings) VALUES(?,?,?) RETURNING id",
                (program, version, json.dumps(settings)),
            ).fetchone()[0]
        result = "failed"
        try:
            yield db, ident
            if program in ("listen", "import", "harvest"):
                from airsweeper.listen_conversations import rebuild

                if not db.in_transaction:
                    db.execute("BEGIN IMMEDIATE")
                rebuild(db)
            result = "ok"
        finally:
            if result == "failed":
                db.rollback()
            with db:
                updated = db.execute(
                    "UPDATE runs SET result=?,ended=CURRENT_TIMESTAMP WHERE id=? AND result='running'",
                    (result, ident),
                )
                if updated.rowcount != 1:
                    raise sqlite3.IntegrityError("missing run during finalisation")


def identity(r: dict) -> str:
    """A whole capture identity. A truncated cut does not change it."""
    if r.get("uid"):
        return str(r["uid"])
    samples = r.get("samples")
    if samples is None and r.get("seconds") is not None and r.get("fs"):
        samples = round(float(r["seconds"]) * int(r["fs"]))
    checksum = r.get("checksum") or r.get("sha512") or r.get("sha256")
    if r.get("start") and r.get("hz") and r.get("fs") and (samples is not None or checksum):
        return _key(
            "capture",
            int(r["hz"]),
            int(r["fs"]),
            _stamp(r["start"]),
            samples,
            checksum or "",
            (r.get("radio"), str(Path(r["path"]).absolute())) if not checksum else None,
        )
    if checksum:
        return _key("checksum", checksum)
    return _key("unidentified", str(Path(r["path"]).absolute()))


def _source(r: dict, row: dict, folder: Path) -> dict:
    if r.get("path"):
        return r
    # Loose reports may predate capture identity. Do not merge unrelated
    # recordings just because two independent exports used the same basename.
    name = row.get("recording") or "."
    return {
        "path": str((folder / name).absolute()),
        "uid": row.get("recording_uid"),
        "radio": row.get("receiver"),
        "hz": row.get("centre_hz"),
        "fs": row.get("sample_rate"),
        "start": row.get("recording_start"),
        "samples": row.get("recording_samples"),
        "seconds": row.get("recording_seconds"),
        "checksum": row.get("recording_checksum"),
    }


def _compatible_capture(legacy: tuple, r: dict) -> bool:
    """Missing v1 metadata is not a conflict, but a reused path is not proof."""
    radio, hz, rate, start, seconds = legacy
    if radio and r.get("radio") and radio != str(r["radio"]):
        return False
    try:
        for old, key in ((hz, "hz"), (rate, "fs"), (seconds, "seconds")):
            if old is not None and r.get(key) not in (None, "") and old != float(r[key]):
                return False
        if start and r.get("start") and _stamp(start) != _stamp(r["start"]):
            return False
        rate = rate or r.get("fs")
        if seconds is not None and rate and r.get("samples") not in (None, ""):
            return round(float(seconds) * int(rate)) == int(r["samples"])
    except TypeError, ValueError, OverflowError:
        return False
    return True


def _recording(db: sqlite3.Connection, r: dict) -> int:
    uid = identity(r)
    path = str(r["path"])
    old = db.execute("SELECT recording FROM recording_identity WHERE uid=?", (uid,)).fetchone()
    if old:
        db.execute(
            "UPDATE recording_identity SET location=? WHERE uid=? AND location<>?",
            (path, uid, path),
        )
        return old[0]
    other = db.execute(
        """SELECT id,recording,radio,centre_hz,rate,start,seconds FROM recordings
           LEFT JOIN recording_identity ON recordings.id=recording WHERE recordings.path=?""",
        (path,),
    ).fetchone()
    if other and other[1] is None and _compatible_capture(other[2:], r):
        rec = other[0]
    else:
        # A generated suffix can itself be a literal path. Never adopt that row.
        if other:
            base = path = f"{path}#{uid}"
            suffix = 0
            while db.execute("SELECT 1 FROM recordings WHERE path=?", (path,)).fetchone():
                suffix += 1
                path = f"{base}#{suffix}"
        rec = db.execute(
            """INSERT INTO recordings(path,radio,centre_hz,rate,start,seconds) VALUES(?,?,?,?,?,?)
               RETURNING id""",
            (path, r.get("radio"), r.get("hz"), r.get("fs"), r.get("start"), r.get("seconds")),
        ).fetchone()[0]
    db.execute("INSERT INTO recording_identity VALUES(?,?,?)", (uid, rec, str(r["path"])))
    return rec


def _with_peak(row: dict, folder: Path) -> dict:
    """Measure the final sound in a completed pass unless encryption was stated.

    Earlier fragments can be joined or withdrawn when the other readings arrive.
    Do not follow audio references in imported reports or older database rows.
    """
    name = row.get("file")
    if (
        row.get("encrypted") not in (False, None)
        or row.get("status") != "audio"
        or row.get("metadata_only")
        or row.get("protected")
        or (row.get("decoded") or {}).get("protected")
        or not name
        or Path(name).name != name
        or not name.endswith(".mp3")
    ):
        return row
    import numpy as np

    from airsweeper import diagnostics

    # Use the same mono PCM format as the encoder's input, without resampling.
    # Limit returned bytes above the longest joined call (30 minutes at 8 kHz).
    limit = 32 * 1024 * 1024
    try:
        root = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)
        finally:
            os.close(root)
    except FileNotFoundError:
        return row
    with os.fdopen(fd, "rb") as source:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return row
        pcm = diagnostics.run_program(
            [
                "ffmpeg",
                "-nostdin",
                "-threads",
                "1",
                "-f",
                "mp3",
                "-i",
                "pipe:0",
                "-ac",
                "1",
                "-fs",
                str(limit),
                "-f",
                "s16le",
                "pipe:1",
            ],
            stdin=source,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=60,
        ).stdout
    if not pcm or len(pcm) >= limit:
        return row  # A missing or partial measurement cannot establish silence.
    samples = np.frombuffer(pcm, "<i2")
    peak = max(int(samples.max()), -int(samples.min()))
    # A digital zero is below the smallest non-zero sample. Keep JSON finite.
    return {**row, "audio_peak_dbfs": 20 * math.log10(max(peak, 0.5) / 32768)}


def replace(
    db: sqlite3.Connection,
    run_id: int,
    folder: Path,
    rows: Iterable[tuple[str, dict]],
    recording: dict,
    *,
    frequency_hz: int,
    decoder: str,
    generation: int,
    first: int = 0,
    stop: int = 2**63 - 1,
) -> int:
    """Replace a completed pass within the caller's transaction. Never drop observations."""
    if not 0 <= first < stop <= 2**63 - 1 or generation < 0 or not decoder:
        raise ValueError("invalid replacement interval")
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    db.execute("SAVEPOINT decoder_write")
    try:
        rec = _recording(db, recording)
        resolved = (identity(recording), rec) if recording.get("path") else None
        scope = (rec, frequency_hz, decoder)
        if db.execute(
            """SELECT 1 FROM decoder_passes WHERE recording=? AND frequency_hz=? AND decoder=?
              AND first<? AND stop>? AND generation>? LIMIT 1""",
            (*scope, stop, first, generation),
        ).fetchone():
            raise ValueError("older decoder generation")
        bounds = (*scope, first, stop)
        where = (
            "recording=? AND frequency_hz=? AND decoder=? AND sample_offset>=? AND sample_offset<?"
        )
        # Leave matching audio rows in place for _item's longest-call UPSERT.
        # A new privacy verdict must still be able to withdraw the old audio.
        rows = list(rows)
        keep = [
            _key(
                identity(recording),
                row["sample_offset"],
                frequency_hz,
                row["mode"],
                str(row.get("slot") or ""),
                row.get("event_index", 0),
            )
            for kind, row in rows
            if kind == "calls"
            and row.get("file")
            and row.get("mode")
            and not row.get("encrypted")
            and not row.get("metadata_only")
        ]
        db.execute(f"DELETE FROM messages WHERE {where}", bounds)
        if keep:
            where += " AND event_key NOT IN (SELECT value FROM json_each(?))"
            bounds = (*bounds, json.dumps(keep))
        db.execute(
            f"UPDATE positions SET call=NULL WHERE call IN (SELECT id FROM calls WHERE {where})",
            bounds,
        )
        db.execute(f"DELETE FROM calls WHERE {where}", bounds)
        count = 0
        for kind, row in rows:
            if not first <= row["sample_offset"] < stop or row["frequency_hz"] != frequency_hz:
                raise ValueError("row outside replacement interval")
            if row.get("status") == "failed":
                raise ValueError("failed pass cannot replace content")
            if kind == "calls":
                row = _with_peak(row, folder)
            _item(
                db, run_id, recording, {**row, "decoder": decoder}, kind, folder, resolved=resolved
            )
            count += 1
        db.execute(
            "INSERT OR REPLACE INTO decoder_passes VALUES(?,?,?,?,?,?)",
            (*scope, first, stop, generation),
        )
    except BaseException:
        db.execute("ROLLBACK TO decoder_write")
        raise
    finally:
        db.execute("RELEASE decoder_write")
    return count


def _observation(db: sqlite3.Connection, identity: tuple, row: dict) -> str:
    path, run, rec, utc, hz, protocol, fields = identity
    offset = row["sample_offset"]
    key = _key(path, offset, hz, protocol, row.get("event_index", 0))
    db.execute(
        """INSERT INTO observations(event_key,run,recording,sample_offset,utc,frequency_hz,protocol,
      width_hz,duration_s,level_db,modulation,symbol_rate,deviation_hz,sync,layout,group_id,fields)
      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
      ON CONFLICT(event_key) DO UPDATE SET run=excluded.run,fields=json_patch(fields,excluded.fields),
      width_hz=coalesce(excluded.width_hz,width_hz),duration_s=coalesce(excluded.duration_s,duration_s),
      level_db=coalesce(excluded.level_db,level_db),modulation=coalesce(excluded.modulation,modulation),
      symbol_rate=coalesce(excluded.symbol_rate,symbol_rate),deviation_hz=coalesce(excluded.deviation_hz,deviation_hz),
      sync=coalesce(excluded.sync,sync),layout=coalesce(excluded.layout,layout),group_id=coalesce(excluded.group_id,group_id)""",
        (
            key,
            run,
            rec,
            offset,
            utc,
            hz,
            protocol,
            *(
                row.get(name)
                for name in (
                    "width_hz",
                    "duration_s",
                    "level_db",
                    "modulation",
                    "symbol_rate",
                    "deviation_hz",
                    "sync",
                    "layout",
                    "group_id",
                )
            ),
            fields,
        ),
    )

    return key


def call_index(source, destination) -> int:
    """A protected pair may share its onset and slot with other pairs."""
    return 1 + int(_key("pair", str(source or ""), str(destination or ""))[:15], 16)


def _same_dmr_fix(db, rec, hz, protocol, utc, typed, key) -> str | None:
    """Return the event key of the row that already holds this fix, if there is one.

    A packet row takes the place of a voice row, because only it names the radio. Every listen
    window that decoded the fix owns the row that stays."""

    def report(fields, utc, hz):
        row = {**fields, **fields.get("decoded", {})}
        at = datetime.fromisoformat(utc).timestamp()
        return {**row, "protocol": protocol, "frequency_hz": hz, "at": at}

    new = report(typed, utc, hz)
    when = datetime.fromisoformat(utc)
    window = "coalesce(json_extract(m.fields,'$.decoded.time_window_s'),json_extract(m.fields,'$.time_window_s'))"
    rows = db.execute(
        f"""SELECT m.event_key,m.fields,m.utc,m.frequency_hz FROM messages m
        JOIN positions p ON p.message=m.id
        WHERE m.recording=? AND m.protocol=? AND abs(m.frequency_hz-?)<=12500 AND m.event_key<>?
        AND abs(p.latitude-?)<1e-5 AND abs(p.longitude-?)<1e-5
        AND m.utc<=? AND (m.utc>=? OR {window} IS NOT NULL)""",
        (
            *(rec, protocol, hz, key, new["latitude"], new["longitude"]),
            _stamp((when + timedelta(seconds=(new.get("time_window_s") or 0) + 2)).isoformat()),
            _stamp((when - timedelta(seconds=2)).isoformat()),
        ),
    ).fetchall()
    kept, voice = None, []
    for old, fields, *place in rows:
        row = report(json.loads(fields), *place)
        if same_dmr_report(new, row):
            if names_radio(row):
                kept = kept or old
            else:
                voice.append(old)
    owned = db.execute("SELECT 1 FROM sqlite_master WHERE name='listen_rows'").fetchone()
    for old in voice:
        if owned:
            db.execute(
                """INSERT OR IGNORE INTO listen_rows SELECT checkpoint,kind,? FROM listen_rows
                WHERE kind='messages' AND event_key=?""",
                (kept or key, old),
            )
            db.execute("DELETE FROM listen_rows WHERE kind='messages' AND event_key=?", (old,))
        db.execute("DELETE FROM messages WHERE event_key=?", (old,))
    return kept


def _item(
    db: sqlite3.Connection,
    run_id: int,
    r: dict,
    row: dict,
    kind: str,
    folder: Path,
    *,
    resolved: tuple[str, int] | None = None,
) -> str | None:
    r = _source(r, row, folder)
    uid, rec = resolved or (identity(r), _recording(db, r))
    utc = _stamp(row.get("utc") or row.get("start_utc") or r["start"])
    hz = int(row.get("frequency_hz") or row.get("control_hz") or round(float(row["mhz"]) * 1e6))
    protocol = row.get("mode") or row.get("format") or row.get("system") or "control"
    decoded = row.get("decoded")
    flag = row.get("encrypted")
    if flag is None and isinstance(decoded, dict):
        flag = decoded.get("encrypted")
        # A decoded flag is boolean (or 1); arbitrary text is a field value.
        if not (flag is True or (type(flag) is int and flag)):
            flag = None
    encrypted = int(str(flag if flag is not None else "").lower() not in ("", "none", "0", "false"))
    if kind == "calls" and encrypted and "event_index" not in row:
        row = {**row, "event_index": call_index(row.get("source"), row.get("destination"))}
    typed = normalise(row, protocol, kind)
    if encrypted and weak_protection(typed):
        raise ValueError("decoded weak protection cannot be encrypted")
    fields = json.dumps(typed, ensure_ascii=False, allow_nan=False, sort_keys=True)
    if "sample_offset" in row and (
        type(row["sample_offset"]) is not int or row["sample_offset"] < 0
    ):
        raise ValueError("expected absolute sample offset")
    if kind == "observations":
        return _observation(db, (uid, run_id, rec, utc, hz, protocol, fields), typed)
    if kind == "calls":
        name = row.get("file")
        audio = (
            str(folder.absolute() / name)
            if name and name.endswith(".mp3") and Path(name).name == name
            else None
        )
        # A failed stretch can resolve to several slots with later first
        # voice samples. Its transmission onset is shared by all of them.
        onset = _stamp(row.get("onset_utc") or utc)
        if row.get("status") == "failed":
            if db.execute(
                """SELECT 1 FROM calls WHERE recording=? AND frequency_hz=? AND protocol=?
                AND coalesce(json_extract(fields,'$.onset_utc'),utc)=? AND status IS NOT 'failed'""",
                (rec, hz, protocol, onset),
            ).fetchone():
                return
        else:
            db.execute(
                "DELETE FROM calls WHERE recording=? AND frequency_hz=? AND protocol=? AND utc=? AND status='failed'",
                (rec, hz, protocol, onset),
            )
        key = _key(
            uid,
            row.get("sample_offset", utc),
            hz,
            protocol,
            str(row.get("slot") or ""),
            row.get("event_index", 0),
        )
        if "sample_offset" not in row and (
            "event_index" not in row
            or (
                encrypted
                and row["event_index"] == call_index(row.get("source"), row.get("destination"))
            )
        ):
            # Accept checkpoints and imports written with the old filename-based key.
            old = db.execute(
                """SELECT event_key FROM calls c JOIN call_observations o ON o.call=c.id
                WHERE recording=? AND frequency_hz=? AND protocol=? AND utc=? AND coalesce(slot,0)=?
                AND json_extract(fields,'$.event_index') IS NULL AND o.encrypted=? AND (?=0 OR (coalesce(source,'')=? AND coalesce(destination,'')=?)) LIMIT 1""",
                (
                    rec,
                    hz,
                    protocol,
                    utc,
                    int(row.get("slot") or 0),
                    encrypted,
                    encrypted,
                    str(row.get("source") or ""),
                    str(row.get("destination") or ""),
                ),
            ).fetchone()
            if old and old[0] != key:
                db.execute("UPDATE calls SET event_key=? WHERE event_key=?", (key, old[0]))
        db.execute(
            """INSERT INTO calls(event_key,run,recording,utc,frequency_hz,protocol,status,slot,seconds,source,destination,encrypted,mp3,fields)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(event_key) DO UPDATE SET fields=excluded.fields,
        mp3=CASE WHEN excluded.encrypted=0 THEN excluded.mp3 END,run=excluded.run,
        status=excluded.status,seconds=excluded.seconds,source=excluded.source,destination=excluded.destination,encrypted=excluded.encrypted
        WHERE EXISTS (SELECT 1 FROM call_observations o WHERE o.call=calls.id AND (
            (excluded.encrypted AND NOT o.encrypted)
            OR (NOT o.available AND excluded.mp3 IS NOT NULL)
            OR ((NOT o.available OR excluded.mp3 IS NOT NULL)
                AND coalesce(excluded.seconds,0)>=coalesce(calls.seconds,0))))""",
            (
                key,
                run_id,
                rec,
                utc,
                hz,
                protocol,
                row.get("status"),
                row.get("slot") or None,
                row.get("seconds") or None,
                row.get("source"),
                row.get("destination"),
                encrypted,
                audio,
                fields,
            ),
        )
        return key
    data = row.get("decoded", row)
    if not isinstance(data, dict):
        raise TypeError("expected decoded fields")
    # Keep raw frame bytes for replay. No partial field is independently
    # searchable as a checked value, text, identity or position.
    marked = "partial_decode" in typed
    raw = data.get("frame_hex")
    if marked:
        data = {}
    check = row.get("check")
    ok = row.get("passed")
    if kind == "positions" and (ok is not True or not check):
        raise ValueError("expected clear data and checked positions")
    if encrypted and (kind != "messages" or raw or data.get("text") or row.get("text")):
        raise ValueError("encrypted messages must withhold raw and text")
    if raw and not marked and (ok is not True or not check):
        raise ValueError("unchecked frame")
    body = bytes.fromhex(raw) if raw else None
    if "sample_offset" in row:
        key = _key(
            uid,
            row["sample_offset"],
            hz,
            protocol,
            kind,
            row.get("event_index", 0),
            body.hex() if body else "",
        )
    else:
        key = _key(
            uid,
            utc,
            hz,
            protocol,
            kind,
            {k: v for k, v in row.items() if k not in ("recording", "file")},
        )
    if marked:
        # A successful reading at the same sample is separate evidence. Never
        # patch either payload into the other or inherit the other's check.
        key = _key("partial_decode", key)
    # The packet slicer merges phases within 4 ms. A different FFT length can
    # move the first valid phase by a symbol. Keep the original key and sample
    # together if the same checked frame is already there.
    packet = bool(body) and protocol in ("ax25", "il2p", "fx25", "aprs")
    if (
        kind in ("messages", "positions")
        and ok
        and "sample_offset" in row
        and (packet or (protocol in ("pocsag", "flex") and "event_index" in row))
    ):
        stamp = datetime.fromisoformat(utc)
        delta = timedelta(milliseconds=4)
        existing = db.execute(
            """SELECT event_key FROM messages WHERE recording=? AND protocol=? AND frequency_hz=?
            AND utc>? AND utc<? AND passed=1 AND raw IS ? AND event_key<>?
            AND coalesce(json_extract(fields,'$.event_index'),0)=? LIMIT 1""",
            (
                rec,
                protocol,
                hz,
                _stamp((stamp - delta).isoformat()),
                _stamp((stamp + delta).isoformat()),
                body,
                key,
                row.get("event_index", 0),
            ),
        ).fetchone()
        if existing:
            if not packet or kind != "positions":
                return existing[0]
            # A new reader may have recovered a fix for a stored message. Patch
            # that parent without moving its clock, then upsert its position.
            key = existing[0]
            for clock in ("sample_offset", "utc", "start_utc"):
                typed.pop(clock, None)
            fields = json.dumps(typed, ensure_ascii=False, allow_nan=False, sort_keys=True)
    if (
        kind == "positions"
        and protocol.startswith("dmr-")
        and (kept := _same_dmr_fix(db, rec, hz, protocol, utc, json.loads(fields), key))
    ):
        return kept
    saved = db.execute(
        """INSERT INTO messages(event_key,run,recording,utc,frequency_hz,protocol,variant,frame_type,check_kind,passed,snr,encrypted,text,fields,raw,decoder,version)
    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,coalesce(?,(SELECT version FROM runs WHERE id=?)))
    ON CONFLICT(event_key) DO UPDATE SET run=excluded.run,
        fields=CASE WHEN ? THEN excluded.fields ELSE json_patch(fields,excluded.fields) END,
        text=coalesce(excluded.text,text),variant=coalesce(excluded.variant,variant), snr=coalesce(excluded.snr,snr),
        decoder=excluded.decoder, version=excluded.version,
        passed=CASE WHEN ? THEN excluded.passed ELSE coalesce(excluded.passed,passed) END,
        check_kind=coalesce(excluded.check_kind,check_kind)
        WHERE messages.passed IS NOT 1 OR excluded.passed=1 RETURNING id""",
        (
            key,
            run_id,
            rec,
            utc,
            hz,
            protocol,
            data.get("variant"),
            data.get("type", kind),
            check,
            ok,
            typed.get("snr_db"),
            encrypted,
            data.get("text"),
            fields,
            body,
            typed.get("decoder", protocol),
            typed.get("decoder_version"),
            run_id,
            marked,
            marked,
        ),
    ).fetchone()
    if not saved:
        return
    mid = saved[0]
    if kind == "positions":
        call = db.execute(
            "SELECT matched FROM position_matches WHERE message=?", (mid,)
        ).fetchone()[0]
        db.execute(
            """INSERT INTO positions(message,call,latitude,longitude,altitude,speed,course,format) VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(message) DO UPDATE SET call=excluded.call,latitude=excluded.latitude,longitude=excluded.longitude,altitude=excluded.altitude,speed=excluded.speed,course=excluded.course,format=excluded.format""",
            (
                mid,
                call,
                row["latitude"],
                row["longitude"],
                row.get("altitude", data.get("altitude_m", data.get("altitude"))),
                row.get(
                    "speed",
                    data.get(
                        "speed_kmh", data.get("speed") if row.get("format") != "aprs" else None
                    ),
                ),  # In an AX.25 frame, decoded.speed is the modem's baud rate.
                row.get("course", data.get("course_deg", data.get("course"))),
                row.get("format") or protocol,
            ),
        )

    return key


def insert(
    db: sqlite3.Connection,
    run_id: int,
    folder: Path,
    rows: Iterable[tuple[str, dict]],
    recording: dict,
) -> int:
    """Join the caller's transaction so progress and decoded rows commit together."""
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    total = 0
    for kind, row in rows:
        _item(db, run_id, recording, row, kind, folder)
        total += 1
    return total


def write(
    db: sqlite3.Connection,
    run_id: int,
    folder: Path,
    rows: Iterable[tuple[str, dict]],
    recording: dict | None = None,
) -> int:
    """Commit small batches and link only unambiguous same-recording fixes."""
    from itertools import batched

    total = 0
    for batch in batched(rows, 256, strict=False):
        with db:
            total += insert(db, run_id, folder, batch, recording or {})
    return total


def reports(folder: Path, *, data: bool) -> Iterator[tuple[str, dict]]:
    for name in ("calls", "messages", "positions", "channels"):
        if name != "calls" and not data:
            continue
        p = folder / (name + ".jsonl")
        if p.is_file():
            with p.open() as stream:
                for line in stream:
                    yield name, json.loads(line)
        elif name == "calls" and (folder / "calls.csv").is_file():
            with (folder / "calls.csv").open(newline="") as stream:
                for row in csv.DictReader(stream):
                    yield name, row


def _call_fields(fields: str, encrypted: int, status: str | None) -> str:
    """Overlay current publication columns without changing the stored fields."""
    data = json.loads(fields)
    if encrypted or status == "encrypted-skip":
        data["encrypted"] = True
        data["status"] = status if status is not None else "encrypted-skip"
        data.pop("file", None)
        data.pop("mp3", None)
    else:
        if data.get("encrypted") is not None:
            data["encrypted"] = bool(encrypted)
        if status is not None:
            data["status"] = status
    return json.dumps(data, ensure_ascii=False, allow_nan=False)


def _query(db: sqlite3.Connection, args: argparse.Namespace, stream: TextIO) -> None:
    columns = "m.fields,m.text"
    conditions = []
    values = []
    if args.kind == "messages" and args.protocol in (None, "pocsag"):
        columns = """CASE WHEN m.protocol='pocsag'
            THEN page_fields(m.id,m.passed,m.fields) ELSE m.fields END AS fields,
            CASE WHEN m.protocol='pocsag' AND alternative(m.id,m.passed,m.fields)
            THEN NULL ELSE m.text END AS text"""
        if args.words or args.text:
            conditions.append("(m.protocol<>'pocsag' OR NOT alternative(m.id,m.passed,m.fields))")
    query = f"""SELECT m.utc,m.frequency_hz,m.protocol,{columns},p.latitude,p.longitude
        FROM messages m LEFT JOIN positions p ON p.message=m.id"""
    if args.kind == "observations":
        query = "SELECT utc,frequency_hz,protocol,fields,NULL AS text,NULL AS latitude,NULL AS longitude FROM observations"
    if args.kind == "calls":
        db.create_function("call_fields", 3, _call_fields)
        query = """SELECT utc,frequency_hz,protocol,
            call_fields(fields,encrypted,status) AS fields,
            NULL AS text,NULL AS latitude,NULL AS longitude FROM calls"""
    if args.kind == "positions" or args.format == "geojson":
        conditions.append("latitude IS NOT NULL")
    if args.protocol:
        conditions.append("protocol=?")
        values.append(args.protocol)
    if args.mhz:
        conditions.append("frequency_hz=?")
        values.append(round(args.mhz * 1e6))
    if args.after:
        conditions.append("utc>=?")
        values.append(_stamp(args.after))
    if args.before:
        conditions.append("utc<?")
        values.append(_stamp(args.before))
    if args.words:
        if args.kind in ("calls", "observations"):
            raise ValueError("word search needs messages")
        conditions.append("m.id IN (SELECT rowid FROM search WHERE search MATCH ?)")
        values.append('"' + args.words.replace('"', '""') + '"')
    if args.text:
        conditions.append("instr(lower(text),lower(?))>0")
        values.append(args.text)
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    cursor = db.execute(query + " ORDER BY utc DESC LIMIT ?", (*values, args.limit))
    writer = csv.writer(stream)
    if args.format == "csv":
        writer.writerow(col[0] for col in cursor.description)
    if args.format == "geojson":
        stream.write('{"type":"FeatureCollection","features":[')
    for i, row in enumerate(cursor):
        if args.format == "csv":
            writer.writerow(
                "'" + v if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@")) else v
                for v in row
            )
        elif args.format == "geojson":
            if i:
                stream.write(",")
            json.dump(
                {
                    "type": "Feature",
                    "geometry": {
                        "type": "Point",
                        "coordinates": [row["longitude"], row["latitude"]],
                    },
                    "properties": json.loads(row["fields"]),
                },
                stream,
            )
        else:
            print(row["fields"], file=stream)
    if args.format == "geojson":
        stream.write("]}\n")


def command(argv: list[str], default: Path = Path("calls/listen.db")) -> int:
    parser = argparse.ArgumentParser(prog="airsweeper listen " + argv[0])
    parser.add_argument("--database", type=Path, default=default)
    if argv[0] == "import":
        parser.add_argument("folders", type=Path, nargs="+")
        parser.add_argument(
            "--save-data", action="store_true", help="include checked positions and messages"
        )
    else:
        parser.add_argument(
            "--kind", choices=("messages", "positions", "calls", "observations"), default="messages"
        )
        parser.add_argument("--format", choices=("csv", "jsonl", "geojson"), default="jsonl")
        parser.add_argument("--output", type=Path)
        parser.add_argument("--protocol")
        parser.add_argument("--mhz", type=float)
        parser.add_argument("--text")
        parser.add_argument("--words", help="search for an indexed phrase")
        parser.add_argument("--from", dest="after")
        parser.add_argument("--to", dest="before")
        parser.add_argument("--limit", type=int, default=-1)
    args = parser.parse_args(argv[1:])
    try:
        if argv[0] == "import":
            from airsweeper import diagnostics

            with (
                diagnostics.command("import") as active,
                diagnostics.phase("write"),
                run(args.database, {"data": args.save_data}, "import") as (db, ident),
            ):
                count = sum(
                    write(db, ident, p, reports(p, data=args.save_data)) for p in args.folders
                )
                if active:
                    active.job.rows(count)
                print(count, "rows read")
        else:
            with closing(_open(args.database, read_only=True)) as db:
                # Keep the conflict scan and the filtered rows on one snapshot.
                db.execute("BEGIN")
                if args.output:
                    with os.fdopen(
                        os.open(args.output, os.O_EXCL | os.O_CREAT | os.O_WRONLY, 0o600),
                        "w",
                        newline="",
                    ) as stream:
                        _query(db, args, stream)
                else:
                    _query(db, args, sys.stdout)
    except MissingObservations as exc:
        print(exc, file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError, OverflowError) as exc:
        print("listen", argv[0], "failed", type(exc).__name__, file=sys.stderr)
        return 1
    return 0


POSITION_CHECKS = {
    "dsc-vhf": "ITU-R M.493 symbol checks and ECC",
    "dsc-mf": "ITU-R M.493 symbol checks and ECC",
    "acars": "ARINC 618 odd parity and CRC-16/KERMIT",
    "ais": "HDLC CRC-16 FCS",
    "rs41": "block CRC",
    "dfm": "Hamming",
    "m10": "Meteomodem checksum",
    "m20": "Meteomodem checksum",
    "imet4": "GPS and PTU CRC",
    "imet54": "CRC or ECC",
    "lms6": "frame CRC",
    "meisei": "BCH",
    "beacon-406": "BCH-1 and BCH-2",
    "iridium": "IRA BCH and parity",
    "dgps": "RTCM word parity",
    "beacon-406-sgb": "BCH(250,202)",
    "ads-b": "CRC-24",
    "mode-s": "CRC-24",
    "uat": "Reed-Solomon",
    "aero": "Aero signal unit CRC-16",
    "hfdl": "HFDL LPDU FCS",
    "aprs": "AX.25 FCS",
    "dmr-lrrp": "DMR CRC32",
    "ysf": "YSF GPS sum",
    "m17": "LSF CRC16",
    "dstar-dprs": "DPRS CRC16",
    "dstar-nmea": "NMEA XOR",
    "dmr-gps": "embedded link control sum",
    "dmr-udt": "UDT CRC-16",
    "dmr-lip": "USBD CRC-16",
    "dmr-hytera": "DMR CRC32",
    "dmr-locn": "DMR CRC32",
    "nxdn": "LICH parity, block CRC and packet CRC32",
    "dpmr": "paired CCH Hamming and CRC7",
    "tetra-lip": "BSCH and SCH CRC16",
    "meshtastic": "LoRa PHY CRC-16",
    "meshcore": "LoRa PHY CRC-16 and Ed25519",
}


def _begin_window(db: sqlite3.Connection, key: str, replaces: Sequence[str] = ()) -> None:
    """Release only rows owned exclusively by a superseded listen checkpoint."""
    db.execute("""CREATE TABLE IF NOT EXISTS listen_rows(
      checkpoint TEXT,kind TEXT,event_key TEXT,PRIMARY KEY(checkpoint,kind,event_key))""")
    db.execute("CREATE INDEX IF NOT EXISTS listen_owners ON listen_rows(kind,event_key)")
    prefixes = replaces or (key.rsplit(":", 1)[0] + ":",)
    superseded = [
        old
        for prefix in prefixes
        for (old,) in db.execute(
            "SELECT key FROM progress WHERE key GLOB ? AND key<>?", (prefix + "*", key)
        )
    ]
    for old in superseded:
        for table in ("messages", "calls", "observations"):
            keys = """SELECT r.event_key FROM listen_rows r WHERE r.checkpoint=? AND r.kind=?
              AND NOT EXISTS (SELECT 1 FROM listen_rows o WHERE o.kind=r.kind
                 AND o.event_key=r.event_key AND o.checkpoint<>r.checkpoint)"""
            if table == "calls":
                db.execute(
                    f"UPDATE positions SET call=NULL WHERE call IN (SELECT id FROM calls WHERE event_key IN ({keys}))",
                    (old, table),
                )
            db.execute(f"DELETE FROM {table} WHERE event_key IN ({keys})", (old, table))
        db.execute("DELETE FROM listen_rows WHERE checkpoint=?", (old,))
        db.execute("DELETE FROM progress WHERE key=?", (old,))


def save_batch(
    store: tuple[sqlite3.Connection, int],
    folder: Path,
    recording: dict | Sequence[dict],
    key: str,
    batch: dict,
    *,
    clear_fault: str | None = None,
    replaces: Sequence[str] = (),
) -> None:
    """Only called with positions from the checked radio readers.

    For a stream of several files give them all. Each row's _file says which one holds it, and
    replaces has the start of each key that the stream takes the place of.
    """
    db, ident = store
    recordings = [recording] if isinstance(recording, dict) else recording

    def split(row: dict) -> tuple[dict, dict]:
        row = row.copy()
        return recordings[row.pop("_file", 0)], row

    rows = [("calls", v) for v in batch["calls"]]
    rows.extend(
        (
            "positions",
            {
                **v,
                "passed": True,
                "check": (
                    v["check"]
                    if v.get("mode") in ("lora", "meshtastic", "meshcore")
                    and v["format"] in POSITION_CHECKS
                    and v.get("check")
                    else POSITION_CHECKS[v["format"]]
                ),
            },
        )
        for v in batch["positions"]
    )
    rows.extend(("messages", v) for v in batch["messages"])
    rows.extend(("observations", v) for v in batch.get("observations", []))
    with db:
        if key.startswith("window:"):
            db.execute("BEGIN IMMEDIATE")
            _begin_window(db, key, replaces)
            for kind, row in rows:
                source, row = split(row)
                event = _item(db, ident, source, row, kind, folder)
                if event:
                    table = "messages" if kind == "positions" else kind
                    db.execute(
                        "INSERT OR IGNORE INTO listen_rows VALUES (?,?,?)", (key, table, event)
                    )
        else:
            for kind, row in rows:
                source, row = split(row)
                insert(db, ident, folder, [(kind, row)], source)
        if clear_fault is not None:
            db.execute("DELETE FROM progress WHERE key=?", (clear_fault,))
        db.execute(
            "INSERT OR REPLACE INTO progress VALUES (?,?)",
            (key, json.dumps({**batch, "messages": [], "observations": []}, allow_nan=False)),
        )
