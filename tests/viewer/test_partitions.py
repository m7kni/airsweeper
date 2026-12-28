"""Exercise the monthly migration on an empty, dedicated replica."""

from datetime import UTC, datetime

import pytest

from airsweeper import listen_search
from airsweeper.harvest import evidence, leases, replica
from tests.viewer.data import trunked

pytest_plugins = ["tests.test_listen_search"]


def _install(pg):
    pg.execute(leases.SCHEMA, prepare=False)
    replica.initialise(pg)
    assert pg.execute(
        "SELECT count(*) FROM radio.migration WHERE name='0090_monthly-frames'"
    ).fetchone() == (1,)


def test_partitioned_replica(postgres, tmp_path):
    pg, _ = postgres
    _install(pg)
    trunked.fill(pg, tmp_path, replica=True)
    replica.initialise(pg)  # Restart after a load is not a conversion.
    assert pg.execute(
        "SELECT bool_and(event_key=encode(event_key_bytes,'hex')) FROM radio.event"
    ).fetchone() == (True,)
    assert pg.execute("""SELECT relname,pg_get_partkeydef(oid) FROM pg_class
        WHERE relnamespace='radio'::regnamespace AND relname IN ('burst','frame')
        ORDER BY 1""").fetchall() == [("burst", "RANGE (t)"), ("frame", "RANGE (t)")]
    assert pg.execute("""SELECT count(DISTINCT tableoid),count(*) FILTER
        (WHERE frame_type='channel grant') FROM radio.frame""").fetchone() == (2, 45)
    assert pg.execute("""SELECT count(*) FROM radio.event WHERE kind='frame' AND
        frame_type='channel grant'""").fetchone() == (45,)
    assert pg.execute("""SELECT count(*) FROM radio.call c JOIN radio.event e ON e.id=c.event_id
        WHERE e.kind='call'""").fetchone() == (2,)
    assert pg.execute("""SELECT count(*) FROM radio.position p JOIN radio.event e
        ON e.id=p.event_id""").fetchone() == (1,)
    pg.execute("""INSERT INTO radio.burst(uid,t,sample_start,freq_hz,recording_id,decoder_id,empty)
        SELECT uid,t,0,freq_hz,recording_id,decoder_id,false FROM radio.frame""")
    assert pg.execute("SELECT count(DISTINCT tableoid) FROM radio.burst").fetchone() == (2,)
    assert pg.execute("""SELECT count(*) FROM pg_inherits i JOIN pg_class c ON i.inhrelid=c.oid
        WHERE inhparent IN ('radio.burst'::regclass,'radio.frame'::regclass)
        AND c.reloptions @> ARRAY['autovacuum_vacuum_scale_factor=0.02',
                                   'autovacuum_analyze_scale_factor=0.01']
        AND (SELECT count(*) FROM pg_index x JOIN pg_class j ON x.indexrelid=j.oid
             JOIN pg_am a ON j.relam=a.oid WHERE x.indrelid=c.oid AND amname='brin')=2
        """).fetchone() == (6,)  # Two loaded months and one ready for rollover.


def test_recording_crosses_utc_year(postgres, tmp_path):
    """One recording straddles midnight, even when the session is ahead of UTC."""
    pg, _ = postgres
    _install(pg)
    pg.execute("SET TIME ZONE INTERVAL '+03:00' HOUR TO MINUTE")
    made = trunked.recording("ex-year", datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC))
    for i, second in enumerate((0.5, 1, 1.5)):
        made.heard("dmr", second, event_index=i, decoded={"type": "control", "slot": 1})
    trunked.install(pg, tmp_path, made, replica=True)
    pg.execute("""INSERT INTO radio.burst(uid,t,sample_start,freq_hz,recording_id,decoder_id,empty)
        SELECT uid,t,0,freq_hz,recording_id,decoder_id,false FROM radio.frame""")
    replica.initialise(pg)
    routed = pg.execute("""SELECT f.tableoid='radio.frame_202701'::regclass,
        b.tableoid='radio.burst_202701'::regclass,
        f.tableoid='radio.frame_202612'::regclass, b.tableoid='radio.burst_202612'::regclass
        FROM radio.frame f JOIN radio.burst b USING(recording_id,uid,t) ORDER BY t""").fetchall()
    assert routed == [
        (False, False, True, True),
        (True, True, False, False),
        (True, True, False, False),
    ]
    assert pg.execute("""SELECT count(DISTINCT recording_id),count(*)
        FROM radio.event WHERE kind='frame'""").fetchone() == (1, 3)


def test_refuse_populated_replica(postgres, tmp_path):
    import psycopg

    pg, _ = postgres
    # Reproduce the previous dedicated layout before the monthly installer.
    pg.execute(leases.SCHEMA, prepare=False)
    listen_search.initialise(pg)
    replica._dedicated(pg)
    evidence.migrate(pg)
    trunked.fill(pg, tmp_path, replica=True)
    with pytest.raises(psycopg.errors.RaiseException, match="empty dedicated replica"):
        _install(pg)
    assert pg.execute("SELECT count(*) FROM radio.call").fetchone() == (2,)


def test_control_filters(postgres, tmp_path):
    from airsweeper.listen_frames import frame_columns

    pg, _ = postgres
    _install(pg)
    trunked.fill(pg, tmp_path, replica=True)
    assert (
        pg.execute("""SELECT attname,atttypid::regtype::text FROM pg_attribute
        WHERE attrelid='radio.frame'::regclass AND attname IN
        ('slot','colour','opcode','manufacturer','grant','service') ORDER BY attname""").fetchall()
        == [
            ("colour", "smallint"),
            ("grant", "boolean"),
            ("manufacturer", "smallint"),
            ("opcode", "smallint"),
            ("service", "text"),
            ("slot", "smallint"),
        ]
    )
    # Distinct payloads force a full-table GIN to grow even when many frames
    # have the same control codes. One grant has an uncommon code tuple.
    [before] = pg.execute("SELECT pg_relation_size('radio.event_fields')").fetchone()
    pg.execute("""WITH source AS (SELECT * FROM radio.frame ORDER BY t LIMIT 1)
        INSERT INTO radio.event(t,freq_hz,uid,event_key_bytes,recording_id,protocol_id,decoder_id,
                                kind,checked,frame_type,fields)
        SELECT t,freq_hz,left(k,32)::uuid,decode(k,'hex'),recording_id,protocol_id,decoder_id,kind,checked,
            'tsbk',jsonb_build_object('test',k,'slot','2','colour',7,'manufacturer',0,
                'decoded',jsonb_build_object('slot',null,'opcode',CASE WHEN n=1 THEN '3' ELSE '9' END,
                    'colour',0,'service','control'))
        FROM source,(SELECT n,encode(sha256(int8send(n)),'hex') k FROM generate_series(1,5000) n) v""")
    assert pg.execute("SELECT pg_relation_size('radio.event_fields')").fetchone() == (before,)
    # Positive control: the same volume of searchable messages still grows
    # the GIN. A containment query must be selective, not a match-all object.
    pg.execute("""WITH source AS (SELECT * FROM radio.frame ORDER BY t LIMIT 1)
        INSERT INTO radio.event(t,freq_hz,uid,event_key_bytes,recording_id,protocol_id,decoder_id,
                                kind,checked,fields)
        SELECT t,freq_hz,left(k,32)::uuid,decode(k,'hex'),recording_id,protocol_id,decoder_id,'message',checked,
            jsonb_build_object('sequence',n) FROM source,
            (SELECT n,encode(sha256(int8send(n)),'hex') k FROM generate_series(5001,10000) n) v""")
    pg.execute("VACUUM ANALYSE radio.hot_event")
    assert pg.execute("SELECT pg_relation_size('radio.event_fields')").fetchone()[0] > before
    sql = """EXPLAIN SELECT * FROM radio.hot_event WHERE fields @> '{"sequence":7000}' AND kind """
    assert "event_fields" not in str(pg.execute(sql + "='frame'").fetchall())
    assert "event_fields" in str(pg.execute(sql + "<>'frame'").fetchall())
    pg.execute("ANALYSE radio.frame")
    query = '''SELECT service,manufacturer FROM radio.frame
        WHERE slot=2 AND colour=0 AND opcode=3 AND "grant"'''
    assert pg.execute(query).fetchall() == [("control", 0)]
    [plan] = pg.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + query).fetchone()
    todo = [plan[0]["Plan"]]
    conditions = []
    while todo:
        node = todo.pop()
        todo.extend(node.get("Plans", ()))
        if node["Actual Rows"] and "Index Cond" in node:
            conditions.append(node["Index Cond"])
    assert any(
        all(name in cond for name in ("slot", "colour", "opcode", "grant")) for cond in conditions
    )
    for kind, fields, *codes in pg.execute("""SELECT DISTINCT frame_type,fields-'test',
            slot,colour,opcode,manufacturer,"grant",service FROM radio.frame"""):
        assert tuple(codes) == frame_columns(kind, fields or {})
