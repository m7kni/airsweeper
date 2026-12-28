"""Call updates and browser snapshots with invented metadata."""

import sqlite3
from contextlib import closing

import pytest

from airsweeper import listen_automatic, listen_feed, listen_store, listen_transcribe
from tests.test_web_conversations import API, _client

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


def _message(text, utc, **changes):
    return {
        "mode": "data",
        "frequency_hz": _CALL["frequency_hz"],
        "utc": utc,
        "passed": True,
        "check": "synthetic",
        "decoded": {"text": text},
        **changes,
    }


def test_feed_late_batches(tmp_path):
    source, snapshot = tmp_path / "calls.db", tmp_path / "snapshot.db"
    first = dict(_CALL, seconds=5)
    later = dict(_CALL, utc="2025-01-01T09:00:10Z")
    with listen_store.run(source, {}) as (db, run):
        listen_store.write(
            db,
            run,
            tmp_path,
            [("calls", first), ("messages", _message("early note", "2025-01-01T09:00:11Z"))],
        )
    listen_feed.publish(source, snapshot, tmp_path)

    with listen_store.run(source, {}) as (db, run):
        nested = dict(_CALL, utc="2025-01-01T09:00:01Z", seconds=1)
        listen_store.write(db, run, tmp_path, [("calls", later), ("calls", nested)])
    listen_feed.publish(source, snapshot, tmp_path)
    with _client(tmp_path, conversation_database=snapshot.name) as client:
        [item] = client.get(API, params={"words": "early note"}).json()["items"]
        assert [part["utc"] for part in item["parts"]] == ["2025-01-01T09:00:10.000000Z"]

    with listen_store.run(source, {}) as (db, run):
        listen_store.write(
            db,
            run,
            tmp_path,
            [
                ("messages", _message("late note", "2025-01-01T09:00:04Z")),
                ("messages", _message("bad check", "2025-01-01T09:00:03Z", passed=False)),
                ("messages", _message("protected", "2025-01-01T09:00:02Z")),
                ("messages", _message("outside", "2025-01-01T09:00:07Z")),
            ],
        )
        db.execute("UPDATE messages SET encrypted=1 WHERE text='protected'")
    for _ in range(2):
        listen_feed.publish(source, snapshot, tmp_path)
        with closing(sqlite3.connect(snapshot)) as db:
            assert db.execute("SELECT text FROM messages ORDER BY id").fetchall() == [
                ("early note",),
                ("late note",),
            ]
        with _client(tmp_path, conversation_database=snapshot.name) as client:
            [item] = client.get(API, params={"words": "late note"}).json()["items"]
            assert [message["text"] for message in item["messages"]] == ["late note"]


def test_feed_sparse_documents(tmp_path):
    source, snapshot, speech = (
        tmp_path / name for name in ("calls.db", "snapshot.db", "speech.db")
    )
    with listen_store.run(source, {}) as (db, run):
        second = dict(_CALL, event_index=2, utc="2025-01-01T09:00:10Z")
        listen_store.write(db, run, tmp_path, [("calls", _CALL), ("calls", second)])
        db.execute("UPDATE calls SET id=100 WHERE id=2")
    with closing(sqlite3.connect(source)) as db, closing(sqlite3.connect(speech)) as copy:
        db.backup(copy)
        with copy:
            copy.execute(
                "INSERT INTO calls SELECT 50,'extra',run,recording,utc,frequency_hz,"
                "protocol,status,slot,seconds,source,destination,encrypted,mp3,fields "
                "FROM calls WHERE id=1"
            )
            copy.execute(
                "CREATE VIEW transcript_document AS SELECT id AS call, 'note '||id AS text FROM calls"
            )
    listen_feed.publish(source, snapshot, tmp_path, speech)
    with closing(sqlite3.connect(snapshot)) as db:
        assert dict(db.execute("SELECT call,text FROM transcript_document")) == {
            1: "note 1",
            100: "note 100",
        }
    with closing(sqlite3.connect(speech)) as copy, copy:
        copy.execute("UPDATE calls SET event_key='different' WHERE id=100")
    with pytest.raises(ValueError, match="transcript copy does not match the call store"):
        listen_feed.publish(source, snapshot, tmp_path, speech)


def test_feed_bounded_delta(tmp_path, monkeypatch):
    source, snapshot = tmp_path / "calls.db", tmp_path / "snapshot.db"
    with listen_store.run(source, {}) as (db, run):
        listen_store.write(
            db,
            run,
            tmp_path,
            [
                ("calls", _CALL),
                *(
                    ("messages", _message("history", "2025-01-01T09:00:20Z", event_index=i))
                    for i in range(2000)
                ),
            ],
        )
        assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 2000
    listen_feed.publish(source, snapshot, tmp_path)
    with listen_store.run(source, {}) as (db, run):
        listen_store.write(
            db, run, tmp_path, [("messages", _message("delta", "2025-01-01T09:00:01Z"))]
        )

    samples = 0
    connect = sqlite3.connect

    class CountingConnection(sqlite3.Connection):
        def set_progress_handler(self, callback, _n, /):
            def count():
                nonlocal samples
                samples += 1
                return callback()

            return super().set_progress_handler(count if callback else None, 100)

    def instrument(path, **options):
        if options.get("uri"):
            options["factory"] = CountingConnection
        return connect(path, **options)

    monkeypatch.setattr(sqlite3, "connect", instrument)
    listen_feed.publish(source, snapshot, tmp_path)
    with closing(connect(snapshot)) as db:
        assert db.execute("SELECT text FROM messages").fetchall() == [("delta",)]
    assert samples < 10, "source reads walked historical messages"
