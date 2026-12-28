"""Reader publication against a disposable replica, with invented events only."""

import pytest

from airsweeper import listen_store
from airsweeper.harvest import leases, replica

pytest_plugins = ["tests.test_listen_search"]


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
