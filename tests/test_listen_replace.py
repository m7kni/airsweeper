"""Reader publication against a disposable replica, with invented events only."""

import json
import sqlite3
from contextlib import closing

import pytest

from airsweeper import listen_store
from airsweeper.harvest import leases, replica

pytest_plugins = ["tests.test_listen_search"]


def test_writer_rebuild(postgres):
    """The same session can outlive the replica and its event_kind type."""
    from airsweeper.listen_replace import Event, replace_reader

    pg, _ = postgres
    for generation in (1, 2):
        if generation == 2:
            pg.execute("DROP SCHEMA radio CASCADE; CREATE SCHEMA radio")
        pg.execute(leases.SCHEMA, prepare=False)
        replica.initialise(pg)
        (rid,) = pg.execute("""INSERT INTO recording(uid,path,start)
            VALUES(gen_random_uuid(),'example','2025-01-01') RETURNING id""").fetchone()
        (did,) = pg.execute(
            "INSERT INTO decoder(name,version) VALUES('example','a') RETURNING id"
        ).fetchone()
        for kind in ("frame", "message"):
            key = listen_store._key("example", generation, kind)
            row = Event(key, "example", kind, "2025-01-01T01:00:00Z", 100000, {}, {})
            replace_reader(pg, rid, did, [row])
            assert pg.execute("SELECT event_key,kind::text FROM radio.event").fetchall() == [
                (key, kind)
            ]
            tables = pg.execute(
                "SELECT 'pg_temp.incoming'::regclass::oid,'pg_temp.ready'::regclass::oid"
            ).fetchone()
            if kind == "frame":
                warm = tables
            else:
                assert tables == warm


def test_multiple_winners(postgres, tmp_path):
    """Fourteen distinct sources, then one changed reader, without attaching databases."""
    from airsweeper.listen_replace import replace_sources
    from tests.viewer.test_harvest_legacy import capture, result

    pg, _ = postgres
    pg.execute(leases.SCHEMA, prepare=False)
    replica.initialise(pg)
    entry = capture(tmp_path, 1)

    def source(number, version):
        name = f"example-{number}"
        folder = tmp_path / f"{name}-{version}"
        path = result(folder, "loose", [(1, entry)])
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                "UPDATE observations SET fields=?,event_key=?",
                (
                    json.dumps({"decoder": name, "decoder_version": version}),
                    listen_store._key(name, version),
                ),
            )
            db.execute(
                "UPDATE work SET decoder=?,settings=?", (name, json.dumps({"build": version}))
            )
            db.execute("UPDATE result SET decoder=?", (name,))
        return path, 1, [name], folder

    def stamp():
        return dict(
            pg.execute("""SELECT d.name,(e.id,e.xmin,r.xmin,b.xmin,d.version)::text FROM event e
            JOIN reading r USING(recording_id,decoder_id) JOIN batch b USING(recording_id,decoder_id)
            JOIN decoder d ON d.id=e.decoder_id""").fetchall()
        )

    inputs = [source(i, "first") for i in range(14)]
    readers = {names[0] for _, _, names, _ in inputs}
    replace_sources(pg, "example", "one", inputs, readers, {})
    before = stamp()
    assert set(before) == readers
    table = pg.execute("SELECT 'pg_temp.incoming'::regclass::oid").fetchone()
    for i in range(14):
        version = f"next-{i}"
        inputs[0] = source(0, version)
        replace_sources(pg, "example", version, inputs, {"example-0"}, {})
        after = stamp()
        assert version in after["example-0"]
        assert after | {"example-0": before["example-0"]} == before
        assert pg.execute("SELECT 'pg_temp.incoming'::regclass::oid").fetchone() == table
    with pytest.raises(ValueError, match="missing reader source"):
        replace_sources(pg, "example", "wrong", inputs, {"example-0", "absent"}, {})
    assert stamp() == after
    assert pg.execute("SELECT digest FROM harvest_source").fetchall() == [("next-13",)]


def test_reader_privacy(postgres):
    from airsweeper.listen_replace import Event, replace_reader

    pg, _ = postgres
    pg.execute(leases.SCHEMA, prepare=False)
    replica.initialise(pg)
    rid, uid = pg.execute("""INSERT INTO recording(uid,path,start)
        VALUES(gen_random_uuid(),'example','2025-01-01') RETURNING id,uid""").fetchone()
    (did,) = pg.execute(
        "INSERT INTO decoder(name,version) VALUES('calls','a') RETURNING id"
    ).fetchone()
    key = listen_store._key("example", "protected")
    pg.execute(
        """INSERT INTO encrypted_copy(recording,event_key,status,encrypted)
        VALUES(%s,%s,'audio',false)""",
        (uid, key),
    )
    pg.execute(
        """INSERT INTO harvest_transcript(event_key,body,body_hash)
        VALUES(%s,'invented',gen_random_uuid())""",
        (key,),
    )
    call = Event(
        key,
        "example",
        "call",
        "2025-01-01T01:00:00Z",
        100000,
        {"encrypted": 0, "mp3": "example.mp3", "status": "audio"},
        {},
    )
    check = """SELECT e.encrypted,c.status,c.mp3,d.text FROM event e JOIN call c ON c.event_id=e.id
        LEFT JOIN document d ON d.event_id=e.id"""
    for _ in range(2):
        replace_reader(pg, rid, did, [call])
        assert pg.execute(check).fetchall() == [(True, "encrypted-skip", None, None)]
        assert pg.execute("SELECT event_key,mp3 FROM encrypted_copy").fetchall() == [
            (key, "example.mp3")
        ]
    pg.execute("DROP TABLE encrypted_copy")
    with pytest.raises(ValueError, match="copy marks"):
        replace_reader(pg, rid, did, [call])
    assert pg.execute(check).fetchall() == [(True, "encrypted-skip", None, None)]


def test_replace_reader(postgres):
    from psycopg.errors import UniqueViolation

    from airsweeper.listen_replace import Event, replace_reader
    from tests.viewer.data import servers

    pg, dsn = postgres
    pg.execute(leases.SCHEMA, prepare=False)
    replica.initialise(pg)
    first, second = [
        row[0]
        for row in pg.execute("""INSERT INTO recording(uid,path,start)
            VALUES(gen_random_uuid(),'first','2025-01-01'),(gen_random_uuid(),'second','2025-01-01')
            RETURNING id""")
    ]
    reader, other = [
        row[0]
        for row in pg.execute("""INSERT INTO decoder(name,version)
            VALUES('one','a'),('two','b') RETURNING id""")
    ]

    def event(i):
        return Event(
            listen_store._key("example", i),
            "example",
            "message",
            "2025-01-01T01:00:00Z",
            100000 + i,
            {"text": f"invented {i}", "encrypted": 0},
            {},
        )

    def retained():
        return pg.execute(
            """SELECT e.id,e.xmin,d.id,d.text,b.xmin,b.source_key
            FROM event e JOIN document d ON d.event_id=e.id JOIN batch b USING(recording_id,decoder_id)
            WHERE (recording_id,decoder_id)<>(%s,%s) ORDER BY e.id""",
            (first, reader),
        ).fetchall()

    def current():
        return pg.execute(
            """SELECT e.freq_hz,d.text,b.source_key,b.rows FROM event e
            JOIN document d ON d.event_id=e.id JOIN batch b USING(recording_id,decoder_id)
            WHERE (recording_id,decoder_id)=(%s,%s)""",
            (first, reader),
        ).fetchall()

    # The same event key can occur on another recording in the dedicated replica.
    replace_reader(pg, second, reader, [event(0)])
    replace_reader(pg, first, other, [event(99)])
    assert (
        pg.execute("""SELECT attname FROM pg_attribute
        WHERE attrelid='event'::regclass AND atttypid='bytea'::regtype AND attname LIKE 'event_key%'""").fetchall()
        == [("event_key_bytes",)]
    )
    assert pg.execute(
        "SELECT event_key,octet_length(event_key_bytes) FROM event ORDER BY id"
    ).fetchall() == [(event(0).event_key, 32), (event(99).event_key, 32)]
    before = retained()
    assert [row[3] for row in before] == ["invented 0", "invented 99"]
    for i in range(14):
        replace_reader(pg, first, reader, [event(i)])
        assert current() == [(100000 + i, f"invented {i}", event(i).event_key, 1)]
        assert retained() == before

    # A conflicting key fails during insertion, after the old events were removed.
    with pytest.raises(UniqueViolation):
        replace_reader(pg, first, reader, [event(14), event(99)])
    assert current() == [(100013, "invented 13", event(13).event_key, 1)]
    assert retained() == before

    with servers.connect(dsn.read_text()) as observer:
        assert observer.execute("SELECT freq_hz FROM radio.event ORDER BY freq_hz").fetchall() == [
            (100000,),
            (100013,),
            (100099,),
        ]
    # A caller publishing several readers can still roll the entire recording back.
    with pytest.raises(UniqueViolation), pg.transaction():
        replace_reader(pg, first, reader, [event(15)])
        assert current() == [(100015, "invented 15", event(15).event_key, 1)]
        replace_reader(pg, first, other, [event(15)])
    assert current() == [(100013, "invented 13", event(13).event_key, 1)]
    assert retained() == before
    replace_reader(pg, first, reader, [])
    assert pg.execute("SELECT count(*) FROM event").fetchone() == (2,)
    assert pg.execute("SELECT count(*) FROM batch").fetchone() == (2,)
    assert retained() == before
