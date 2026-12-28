"""Concurrent catalogue writers and snapshots of private listen databases."""

import multiprocessing
import sqlite3
from contextlib import closing
from importlib.resources import files

import pytest

from airsweeper import listen_store
from airsweeper.catalogue import Catalogue
from airsweeper.web import message_feed


def _record(paths, start, label):
    for path in paths:
        start.wait(timeout=30)
        try:
            with closing(Catalogue(path)) as catalogue:
                catalogue.radio(label, "file")
        except Exception:
            start.abort()
            raise


def test_catalogue_simultaneous_first_open(tmp_path):
    paths = [tmp_path / f"catalogue-{n}.db" for n in range(8)]
    ctx = multiprocessing.get_context("spawn")
    labels = ["one", "two", "three", "four"]
    start = ctx.Barrier(len(labels))
    workers = [ctx.Process(target=_record, args=(paths, start, label)) for label in labels]
    try:
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=45)
            assert worker.exitcode == 0
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.kill()
                worker.join()
    for path in paths:
        with closing(Catalogue(path, readonly=True)) as cat:
            assert cat.rows("PRAGMA journal_mode")[0][0] == "wal"
            assert sorted(row[0] for row in cat.rows("SELECT label FROM radio")) == sorted(labels)


def test_local_during_transcription(tmp_path):
    from tests.test_web_messages import _generate

    root = tmp_path / "source"
    _generate(tmp_path, root)
    source = root / "harvest.db"
    feed = tmp_path / "messages.db"
    with listen_store.run(source, {}, "transcribe"):
        message_feed.local(source, feed)
        with message_feed.snapshot(feed) as db:
            assert [r[0] for r in db.execute("SELECT mode FROM reports ORDER BY mode")] == [
                "lrpt",
                "rs41",
                "sat-telemetry",
            ]
        with (
            listen_store.run(source, {}, "harvest"),
            pytest.raises(ValueError, match="harvest finishes"),
        ):
            message_feed.local(source, feed)


def test_local_ignores_checkpointed_watcher(tmp_path):
    source = tmp_path / "harvest.db"
    with listen_store.run(source, {}, "transcribe") as (db, _):
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        message_feed.local(source, tmp_path / "messages.db")


def test_upgrade_v1_indexes_current_message_text(tmp_path):
    path = tmp_path / "listen.db"
    path.touch(mode=0o600)
    with closing(sqlite3.connect(path)) as db:
        db.executescript(files("airsweeper").joinpath("listen_store.sql").read_text())
        db.execute("INSERT INTO runs(program,version,settings) VALUES('listen','1','{}')")
        db.execute("INSERT INTO recordings(path) VALUES('generated')")
        db.execute("""INSERT INTO messages(event_key,run,recording,utc,frequency_hz,protocol,
                    encrypted,text,fields,decoder,version) VALUES
                    ('generated',1,1,'2025-01-01T00:00:00Z',400000000,'data',0,'before','{}','data','1')""")
        # Version one indexed inserts, but had no update trigger.
        db.execute("UPDATE messages SET text='after'")
        db.commit()
    with listen_store.run(path, {}, "transcribe") as (db, _):
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert [
            r[0] for r in db.execute("SELECT rowid FROM search WHERE search MATCH 'after'")
        ] == [1]
        assert not db.execute("SELECT rowid FROM search WHERE search MATCH 'before'").fetchall()
