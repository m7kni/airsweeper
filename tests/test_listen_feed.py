"""Call updates and browser snapshots with invented metadata."""

import sqlite3
from contextlib import closing

import pytest

from airsweeper import listen_automatic, listen_feed, listen_store, listen_transcribe

_CALL = {
    "mode": "p25",
    "frequency_hz": 440000000,
    "utc": "2025-01-01T09:00:00Z",
    "event_index": 1,
    "seconds": 2,
    "encrypted": False,
}


@pytest.mark.parametrize("name", [None, "retry.mp3"])
def test_call_update(tmp_path, name):
    with listen_store.run(tmp_path / "calls.db", {}) as (db, run):
        first = dict(_CALL, file="first.mp3", status="audio")
        listen_store.write(db, run, tmp_path, [("calls", first)])
        query = "SELECT encrypted,mp3 FROM calls"
        assert [tuple(row) for row in db.execute(query)] == [(0, str(tmp_path / "first.mp3"))]
        retry = dict(first, encrypted=True, status="encrypted-skip", seconds=1, file=name)
        listen_store.write(db, run, tmp_path, [("calls", retry)])
        assert [tuple(row) for row in db.execute(query)] == [(1, None)]


def test_feed_documents(tmp_path):
    source, snapshot = tmp_path / "calls.db", tmp_path / "snapshot.db"
    with listen_store.run(source, {}) as (db, run):
        other = dict(_CALL, event_index=2, encrypted=True)
        listen_store.write(db, run, tmp_path, [("calls", _CALL), ("calls", other)])
        db.executescript(listen_transcribe._SCHEMA + listen_automatic._SCHEMA)
        db.execute("""INSERT INTO automatic_transcripts
            SELECT id,'fixture','1',run,1,'placeholder','en','[]',1,NULL,1 FROM calls""")
        [clear] = db.execute("SELECT id FROM calls WHERE encrypted=0").fetchone()
    listen_feed.publish(source, snapshot, tmp_path)
    with closing(sqlite3.connect(snapshot)) as db:
        documents = dict(db.execute("SELECT call,text FROM transcript_document"))
        assert set(documents) == {clear}
        assert "placeholder" in documents[clear]
