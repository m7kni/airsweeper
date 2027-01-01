"""Call inputs on ordinary and dedicated replicas. Invented metadata only."""

import sqlite3
from contextlib import closing

import pytest

from airsweeper import cli, listen_search, listen_store
from airsweeper.harvest import leases, replica
from airsweeper.listen_replace import replace_sources
from tests.test_call_state import put, reading
from tests.viewer.test_harvest_legacy import result

pytest_plugins = ["tests.test_listen_search"]


def _ordinary(pg, path):
    listen_search.initialise(pg)
    with listen_store.run(path, {}) as (db, run):
        put(db, run, path.parent, [reading(1, 0, 1)])


def test_missing_call_input(postgres, tmp_path):
    pg, _ = postgres
    path = tmp_path / "example.db"
    _ordinary(pg, path)
    assert listen_search.sync(pg, path) == [1, 1, 0]
    snapshot = "SELECT id,digest FROM event JOIN import_source USING(uid)"
    before = pg.execute(snapshot).fetchall()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM call_observations")
        db.execute("UPDATE calls SET status='failed'")
    with pytest.raises(ValueError, match=r"call observations.*reload"):
        listen_search.sync(pg, path)
    assert pg.execute(snapshot).fetchall() == before


def _calls(pg):
    return pg.execute("""SELECT observed_encrypted,observed_available,restricted,historical_reason,
        encrypted,mp3 FROM call JOIN event ON event.id=event_id ORDER BY event_key""").fetchall()


def test_call_digest(postgres, tmp_path):
    pg, _ = postgres
    path = tmp_path / "example.db"
    _ordinary(pg, path)
    audio = str(tmp_path / "placeholder.mp3")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(listen_store.WITHHOLD)
        db.execute("UPDATE call_observations SET restricted=1")
    assert listen_search.sync(pg, path) == [1, 1, 0]
    assert _calls(pg) == [(False, True, False, None, False, audio)]
    assert listen_search.sync(pg, path) == [1, 0, 0]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE call_observations SET available=0")
    assert listen_search.sync(pg, path) == [1, 1, 0]
    assert _calls(pg) == [(False, False, False, None, False, audio)]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE call_observations SET encrypted=1")
    assert listen_search.sync(pg, path) == [1, 1, 0]
    assert _calls(pg) == [(True, False, True, None, True, None)]


@pytest.mark.parametrize("loader", ["ordinary", "replace"])
def test_withheld_clear_audio_survives_load_and_regroup(postgres, tmp_path, loader):
    """A cross-copy restriction from SQLite keeps the clear reference for regroup."""
    pg, dsn = postgres
    path = tmp_path / "listen.db"
    stored_audio = str(tmp_path / "placeholder.mp3")
    expected = str(
        tmp_path / ("placeholder.mp3" if loader == "ordinary" else "audio/placeholder.mp3")
    )
    meta = {
        "centre_hz": 440000000,
        "sample_rate": 48000,
        "recording_start": "2026-01-01T00:00:00Z",
        "recording_samples": 96000,
        "recording_seconds": 2,
    }
    rows = [
        dict(reading(0, 0, 1), recording_uid="clear-recording", **meta),
        dict(reading(1, 10, 1, True), recording_uid="encrypted-recording", **meta),
    ]
    with listen_store.run(path, {}) as (db, run):
        put(db, run, tmp_path, rows)
    with closing(sqlite3.connect(path)) as db:
        keys = dict(
            db.execute(
                """SELECT r.radio,c.event_key FROM calls c
                JOIN recordings r ON r.id=c.recording"""
            ).fetchall()
        )
        assert db.execute(
            """SELECT c.encrypted,c.status,c.mp3,o.encrypted,o.available,o.restricted
                FROM calls c JOIN call_observations o ON o.call=c.id
                JOIN recordings r ON r.id=c.recording WHERE r.radio='receiver0'"""
        ).fetchone() == (1, "encrypted-skip", stored_audio, 0, 1, 1)
    clear_key, encrypted_key = keys["receiver0"], keys["receiver1"]
    if loader == "ordinary":
        listen_search.initialise(pg)
        listen_search.sync(pg, path)
    else:
        pg.execute(leases.SCHEMA, prepare=False)
        replica.initialise(pg)
        replace_sources(pg, "example", "one", [(path, 1, ["dmr"], tmp_path)], {"dmr"}, {})
    check = """SELECT e.encrypted,c.status,c.mp3,c.observed_encrypted,
        c.observed_available,c.restricted FROM event e JOIN call c ON c.event_id=e.id
        WHERE e.event_key=%s"""
    assert pg.execute(check, (clear_key,)).fetchone() == (
        True,
        "encrypted-skip",
        expected,
        False,
        True,
        loader == "ordinary",
    )
    if loader == "ordinary":
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("DELETE FROM calls WHERE event_key=?", (encrypted_key,))
        listen_search.sync(pg, path)
    assert cli.main(["listen", "conversations", "--dsn-file", str(dsn)]) == 0
    assert pg.execute(check, (clear_key,)).fetchone() == (
        False,
        "audio",
        expected,
        False,
        True,
        False,
    )


def _sealed(pg, root):
    pg.execute(leases.SCHEMA, prepare=False)
    replica.initialise(pg)
    entries = [(i, {"metadata": str(root / f"example{i}.sigmf-meta")}) for i in (1, 2)]
    path = result(root / "sealed", "loose", entries)
    with closing(sqlite3.connect(path)) as db, db:
        for i, recording, decoder in [(1, 1, "observe"), (2, 1, "other"), (3, 2, "observe")]:
            db.execute(
                """INSERT INTO calls(event_key,run,recording,utc,frequency_hz,protocol,status,seconds,
                encrypted,mp3,fields) VALUES(?,1,?,'2026-01-01T00:00:01Z',200000000,?,'audio',1,?,?, '{}')""",
                (
                    str(i) * 64,
                    recording,
                    decoder,
                    int(i == 2),
                    None if i == 2 else "placeholder.mp3",
                ),
            )
    return path


def test_historical_input(postgres, tmp_path):
    pg, _ = postgres
    path = _sealed(pg, tmp_path)

    def load(digest="first", *, historical=False):
        listen_search.sync(
            pg,
            path,
            recording=1,
            owner="example",
            part="events",
            digest=digest,
            historical=historical,
        )

    with pytest.raises(ValueError, match=r"call observations.*reload"):
        load()
    load(historical=True)
    why = "accepted_without_observations"
    assert _calls(pg) == [
        (None, None, False, why, False, "placeholder.mp3"),
        (None, None, True, why, True, None),
    ]
    with pytest.raises(ValueError, match=r"call observations.*reload"):
        load()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE call_observations(call INTEGER PRIMARY KEY, encrypted)")
    with pytest.raises(ValueError, match=r"call observations.*reload"):
        load("second", historical=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("ALTER TABLE call_observations ADD COLUMN available")
        db.execute("INSERT INTO call_observations VALUES(1,0,1),(2,1,0)")
    load("second", historical=True)
    assert _calls(pg) == [
        (False, True, False, None, False, "placeholder.mp3"),
        (True, False, True, None, True, None),
    ]


@pytest.mark.parametrize("value", [None, "1", 0.5, 2])
def test_partial_input(postgres, tmp_path, value):
    pg, _ = postgres
    path = _sealed(pg, tmp_path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE call_observations(call INTEGER PRIMARY KEY, encrypted, available)")
        db.execute("INSERT INTO call_observations VALUES(1,0,?),(2,1,0)", (value,))
    with pytest.raises(ValueError, match=r"call observations.*reload"):
        listen_search.sync(
            pg, path, recording=1, owner="example", part="events", digest="a", historical=True
        )
    assert pg.execute("SELECT digest FROM harvest_source").fetchall() == []


def test_selected_input(postgres, tmp_path):
    pg, _ = postgres
    path = _sealed(pg, tmp_path)
    inputs = [(path, 1, ["observe"], path.parent)]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE call_observations(call INTEGER PRIMARY KEY, encrypted, available)")
        db.execute("INSERT INTO call_observations VALUES(1,0,1)")
    replace_sources(pg, "example", "one", inputs, {"observe"}, {})
    expected = [(False, True, False, None, False, str(path.parent / "audio/placeholder.mp3"))]
    assert _calls(pg) == expected
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM call_observations")
    with pytest.raises(ValueError, match=r"call observations.*reload"):
        replace_sources(pg, "example", "two", inputs, {"observe"}, {})
    assert _calls(pg) == expected
    assert pg.execute("SELECT digest FROM harvest_source").fetchall() == [("one",)]


@pytest.mark.parametrize("invalid", ["missing", "non-integer", "null", "historical"])
def test_invalid_winner_call_input(postgres, tmp_path, invalid):
    pg, _ = postgres
    path = _sealed(pg, tmp_path)
    inputs = [(path, 1, ["observe"], path.parent)]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE call_observations(call INTEGER PRIMARY KEY, encrypted, available)")
        db.execute("INSERT INTO call_observations VALUES(1,0,1)")
        db.execute("UPDATE calls SET encrypted=1,mp3=NULL WHERE id=1")
    replace_sources(pg, "example", "one", inputs, {"observe"}, {})
    expected = [(False, True, False, None, True, None)]
    assert _calls(pg) == expected
    before = pg.execute("SELECT id,event_key FROM event ORDER BY id").fetchall()

    # A valid selected call must not be partially republished beside an invalid one.
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE calls SET protocol='observe',recording=1 WHERE id=3")
        if invalid == "historical":
            # Only the historical loader accepts a legacy file without the table.
            db.execute("DROP TABLE call_observations")
        elif invalid == "non-integer":
            db.execute("INSERT INTO call_observations VALUES(3,0,'1')")
        elif invalid == "null":
            db.execute("INSERT INTO call_observations VALUES(3,NULL,1)")
    with pytest.raises(ValueError, match=r"call observations.*reload"):
        replace_sources(pg, "example", "two", inputs, {"observe"}, {})
    assert _calls(pg) == expected
    assert pg.execute("SELECT id,event_key FROM event ORDER BY id").fetchall() == before
    assert pg.execute("SELECT digest FROM harvest_source").fetchall() == [("one",)]
