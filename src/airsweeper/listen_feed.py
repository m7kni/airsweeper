"""Publish a compact browser snapshot of an append-only export."""

import argparse
import fcntl
import importlib
import os
import shutil
import sqlite3
import tempfile
import time
from contextlib import ExitStack, closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from airsweeper import listen_conversations

_SCHEMA = """
CREATE TABLE recordings(id INTEGER PRIMARY KEY, radio, seconds);
CREATE TABLE calls(id INTEGER PRIMARY KEY,event_key,recording,utc,frequency_hz,protocol,status,
 slot,seconds,source,destination,encrypted,mp3,fields,hidden);
CREATE INDEX chronological ON calls(utc,event_key);
CREATE TABLE messages(id INTEGER PRIMARY KEY,recording,utc,frequency_hz,protocol,passed,encrypted,text,fields);
CREATE INDEX matching ON messages(recording,frequency_hz,utc);
CREATE TABLE feed(refreshed TEXT);
CREATE TABLE documents(call INTEGER PRIMARY KEY,text TEXT);
CREATE VIEW transcript_document AS SELECT * FROM documents;
"""
# Private to this publisher. Readers continue to see a version-one snapshot.
_PROGRESS = """
CREATE TABLE IF NOT EXISTS feed_cursor(calls INTEGER NOT NULL, messages INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS feed_windows(
 recording INTEGER, hz INTEGER, start TEXT, stop TEXT NOT NULL,
 PRIMARY KEY(recording,hz,start)
) WITHOUT ROWID;
"""
_BATCH = 256
_MESSAGE = """id,recording,utc,frequency_hz,protocol,passed,encrypted,text,
 CASE WHEN text IS NOT NULL THEN fields END"""
_NOTE = "INSERT OR IGNORE INTO messages VALUES(?,?,?,?,?,?,?,?,?)"


class Reader:
    """Each SELECT runs to completion before any destination work or pause."""

    def __init__(self, db):
        self.db = db
        self.longest = 0.0
        self.reads = 0

    def read(self, sql, params=()):
        time.sleep(0.003)
        start = time.monotonic()
        self.db.set_progress_handler(lambda: int(time.monotonic() - start > 0.25), 1000)
        try:
            with closing(self.db.execute(sql, params)) as cursor:
                return cursor.fetchall()
        finally:
            self.db.set_progress_handler(None, 0)
            self.reads += 1
            self.longest = max(self.longest, time.monotonic() - start)


def _quiet(name, root):
    if not name:
        return False
    path = Path(name).resolve(strict=True)
    if not path.is_relative_to(root) or path.suffix != ".mp3":
        raise ValueError("audio outside the selected folder")
    sf = importlib.import_module("soundfile")
    with sf.SoundFile(path) as clip:
        # Keep even one audible burst. Peak below -50 dBFS throughout is near silence.
        return all(abs(block).max() < 10 ** (-50 / 20) for block in clip.blocks(blocksize=8192))


def _rows(reader, select, last, end):
    while last < end:
        rows = reader.read(
            f"{select} WHERE id>? AND id<=? ORDER BY id LIMIT ?", (last, end, _BATCH)
        )
        if not rows:
            raise ValueError("source row disappeared")
        yield from rows
        last = rows[-1][0]


def _recording(reader, db, last, end):
    db.executemany(
        "INSERT INTO recordings VALUES(?,?,?)",
        _rows(reader, "SELECT id,radio,seconds FROM recordings", last, end),
    )


def _clear(row):
    return row[5] == 1 and not row[6] and row[7] is not None


def _old_notes(reader, db, recording, hz, start, stop, end):
    # Cap the index walk before filtering. Many frames on this frequency can be irrelevant.
    utc, mid = start, -1
    while True:
        rows = reader.read(
            f"""SELECT {_MESSAGE} FROM messages INDEXED BY message_frequency
            WHERE frequency_hz=? AND (utc,id)>(?,?) AND utc<=? ORDER BY utc,id LIMIT ?""",
            (hz, utc, mid, stop, _BATCH),
        )
        db.executemany(_NOTE, (r for r in rows if r[0] <= end and r[1] == recording and _clear(r)))
        if len(rows) < _BATCH:
            break
        mid, _, utc = rows[-1][:3]


def _window_before(db, recording, hz, utc):
    return db.execute(
        "SELECT start,stop FROM feed_windows WHERE recording=? AND hz=? AND start<=? "
        "ORDER BY start DESC LIMIT 1",
        (recording, hz, utc),
    ).fetchone()


def _window(db, recording, hz, start, stop):
    # Coalesce overlapping windows so a late message needs just one indexed lookup.
    scope = (recording, hz)
    earlier = _window_before(db, *scope, start)
    if earlier and earlier[1] >= stop:
        return False
    first = earlier[0] if earlier and earlier[1] >= start else start
    last = _window_before(db, *scope, stop)
    db.execute(
        "DELETE FROM feed_windows WHERE recording=? AND hz=? AND start BETWEEN ? AND ?",
        (*scope, first, stop),
    )
    db.execute(
        "INSERT INTO feed_windows VALUES(?,?,?,?)",
        (*scope, first, max(stop, last[1]) if last else stop),
    )
    return True


def _calls(reader, db, root, last, end, messages, bootstrap):
    select = """SELECT id,event_key,recording,utc,frequency_hz,protocol,status,slot,seconds,
        source,destination,encrypted,mp3,fields FROM calls"""
    added = False
    for row in _rows(reader, select, last, end):
        cid, key, recording, utc, hz, _, _, _, seconds, _, _, encrypted, name, _ = row
        prior = (
            db.execute("SELECT event_key FROM calls WHERE id=?", (cid,)).fetchone()
            if bootstrap
            else None
        )
        if prior:
            if prior[0] != key:
                raise ValueError("source no longer append-only")
        else:
            hidden = (seconds is not None and seconds < 0.7) or (
                not encrypted and _quiet(name, root)
            )
            db.execute("INSERT INTO calls VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (*row, hidden))
            added = True
        # Include the final millisecond for the reader's julianday comparison.
        stop = (
            (datetime.fromisoformat(utc) + timedelta(seconds=seconds or 0, milliseconds=1))
            .isoformat(timespec="microseconds")
            .replace("+00:00", "Z")
        )
        if utc <= stop and _window(db, recording, hz, utc, stop) and messages:
            _old_notes(reader, db, recording, hz, utc, stop, messages)
    return added


def _new_notes(reader, db, last, end):
    for row in _rows(reader, f"SELECT {_MESSAGE} FROM messages", last, end):
        if not _clear(row):
            continue
        _, recording, utc, hz, *_ = row
        window = _window_before(db, recording, hz, utc)
        if window and utc <= window[1]:
            db.execute(_NOTE, row)


def _documents(reader, db):
    views = {r[0] for r in reader.read("SELECT name FROM sqlite_schema WHERE type='view'")}
    if "transcript_document" not in views:
        return
    db.execute("DELETE FROM documents")
    for low, high in db.execute("SELECT min(id),max(id) FROM calls GROUP BY id/128"):
        keys = reader.read("SELECT id,event_key FROM calls WHERE id BETWEEN ? AND ?", (low, high))
        expected = {
            i: (key, encrypted)
            for i, key, encrypted in db.execute(
                "SELECT id,event_key,encrypted FROM calls WHERE id BETWEEN ? AND ?", (low, high)
            )
        }
        clear = set()
        for i, key in keys:
            if i not in expected:
                continue  # The speech copy can have calls in gaps in the published IDs.
            if expected[i][0] != key:
                raise ValueError("transcript copy does not match the call store")
            if not expected[i][1]:
                clear.add(i)
        rows = reader.read(
            "SELECT call,text FROM transcript_document WHERE call BETWEEN ? AND ?", (low, high)
        )
        db.executemany("INSERT INTO documents VALUES(?,?)", (r for r in rows if r[0] in clear))
        if "automatic_document" in views:
            # Restrict before grouping. The full automatic view aggregates the entire store.
            rows = reader.read(
                """SELECT call,'automatic, may contain mistakes'||char(10)||
                group_concat(model||' ('||version||') '||text,char(10)) FROM
                (SELECT a.* FROM automatic_transcripts a JOIN calls c ON c.id=a.call
                WHERE a.call BETWEEN ? AND ? AND c.encrypted=0
                AND a.failure IS NULL AND a.text IS NOT NULL
                ORDER BY a.call,a.priority,a.run DESC,a.model,a.version)
                GROUP BY call""",
                (low, high),
            )
            db.executemany(
                "INSERT OR REPLACE INTO documents VALUES(?,?)", (r for r in rows if r[0] in clear)
            )


def _update(reader, db, root, speech):
    db.execute("PRAGMA foreign_keys=ON")
    fresh = not db.execute("PRAGMA user_version").fetchone()[0]
    if fresh:
        db.executescript(_SCHEMA + "PRAGMA user_version=1;")
    db.executescript(_PROGRESS)
    last_recording = db.execute("SELECT coalesce(max(id),0) FROM recordings").fetchone()[0]
    cursor = db.execute("SELECT calls,messages FROM feed_cursor").fetchone()
    last_call, last_message = cursor or (0, 0)
    # Use one read to take a consistent cut, then release it before paging or opening audio.
    [(recordings, calls, messages)] = reader.read("""SELECT
        (SELECT coalesce(max(id),0) FROM recordings),
        (SELECT coalesce(max(id),0) FROM calls),
        (SELECT coalesce(max(id),0) FROM messages)""")
    if recordings < last_recording or calls < last_call or messages < last_message:
        raise ValueError("source no longer append-only")
    if recordings > last_recording:
        _recording(reader, db, last_recording, recordings)
    # An old snapshot has no call cursor; replay the source calls once without reopening old audio.
    # Without a message cursor, backfill only call windows rather than walking all source messages.
    added = _calls(
        reader,
        db,
        root,
        last_call,
        calls,
        last_message if cursor else messages,
        not fresh and cursor is None,
    )
    if cursor:
        _new_notes(reader, db, last_message, messages)
    _documents(speech, db)
    if fresh or added or recordings > last_recording:
        listen_conversations.rebuild(db)
    db.execute("DELETE FROM feed_cursor")
    db.execute("INSERT INTO feed_cursor VALUES(?,?)", (calls, messages))
    db.execute("CREATE INDEX IF NOT EXISTS newest ON conversations(start_utc DESC,id)")
    db.execute("DELETE FROM feed")
    db.execute("INSERT INTO feed VALUES(?)", (datetime.now(UTC).isoformat(),))
    db.commit()


def publish(source, output, audio, transcripts=None):
    """Own the output exclusively. Never open the source for writing or checkpoint it."""
    if output.parent.stat().st_mode & 0o077 or output.resolve() == source.resolve():
        raise ValueError("choose a separate private folder for the snapshot")
    if output.is_symlink() or (transcripts and transcripts.resolve() == output.resolve()):
        raise ValueError("choose a dedicated snapshot path")
    with output.with_name(output.name + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with tempfile.TemporaryDirectory(dir=output.parent) as folder:
            stage = Path(folder) / "snapshot.db"
            stage.touch(mode=0o600)
            if output.exists():
                shutil.copyfile(output, stage)
            with ExitStack() as stack:

                def open_reader(path):
                    live = stack.enter_context(
                        closing(
                            sqlite3.connect(
                                path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1
                            )
                        )
                    )
                    live.execute("PRAGMA query_only=ON")
                    return Reader(live)

                reader = open_reader(source)
                speech = open_reader(transcripts) if transcripts else reader
                db = stack.enter_context(closing(sqlite3.connect(stage)))
                if (
                    output.exists()
                    and not db.execute("SELECT 1 FROM sqlite_schema WHERE name='feed'").fetchone()
                ):
                    raise ValueError("output is not a browser snapshot")
                _update(reader, db, audio.resolve(strict=True), speech)
            os.replace(stage, output)
            print(f"{reader.reads} reads, longest {reader.longest:.4f}s")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("audio", type=Path)
    parser.add_argument(
        "--transcripts",
        type=Path,
        help="separate listen copy with matching call IDs and event keys",
    )
    args = parser.parse_args()
    publish(args.source, args.output, args.audio, args.transcripts)
