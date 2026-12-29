"""Bound the work of making one recording searchable on a monthly replica."""

import asyncio

import pytest
from psycopg import AsyncConnection, AsyncCursor

from airsweeper.harvest import leases, replica
from airsweeper.viewer import migrate
from airsweeper.viewer.edits import boundaries, items
from airsweeper.viewer.refresh import rules, search_items

pytest_plugins = ["tests.test_listen_search"]


def _monthly(pg) -> None:
    pg.execute(leases.SCHEMA, prepare=False)
    replica.initialise(pg)
    with pg.transaction():
        for group in migrate.SCHEMAS:
            migrate.apply(pg, group)
    pg.execute(
        """SET search_path=radio,public;
        INSERT INTO protocol(name,family) VALUES ('example','example');
        INSERT INTO decoder(name,version) VALUES ('example','1');
        INSERT INTO recording(uid,path,radio,start,seconds,centre_hz,rate)
        SELECT md5('recording '||i)::uuid,'/invented/'||i,'EX','2025-01-01Z',3600,400000000,2400000
        FROM generate_series(1,100) i;
        INSERT INTO event(t,sample_start,freq_hz,uid,event_key_bytes,recording_id,
                          bandwidth_hz,protocol_id,decoder_id,kind,checked,encrypted)
        SELECT '2025-01-01Z',i,400000000,left(k,32)::uuid,decode(k,'hex'),
            CASE WHEN i<=202 THEN 1 ELSE 2+i%98 END,12500,1,1,
            (CASE WHEN i=202 THEN 'call' WHEN i=201 OR i>5000 THEN 'frame'
                ELSE 'message' END)::event_kind,'passed',false
        FROM (SELECT i,encode(sha256(int8send(i)),'hex') k FROM generate_series(1,30000) i) a;
        INSERT INTO call(event_id,status,observed_encrypted,observed_available,restricted)
        SELECT id,'ok',false,true,false FROM event WHERE kind='call';
        INSERT INTO party(scheme,value) VALUES ('example','EX');
        INSERT INTO event_party SELECT id,1,'group',t FROM frame;
        INSERT INTO viewer.item(key,recording,kind,protocol,freq_hz,t,sample,event,alone)
        SELECT e.event_key,r.uid,e.kind::text,'example',e.freq_hz,e.t,e.sample_start,e.id,true
        -- The message and call qualify twice. The last frame belongs to another recording.
        FROM event e JOIN recording r ON r.id=e.recording_id WHERE e.sample_start IN (1,201,202,5001);
        INSERT INTO viewer.edit(item,kind,subject,source,value)
        SELECT id,'note','','hand','"example note"' FROM viewer.item;
        ANALYZE hot_event; ANALYZE frame; ANALYZE recording;""",
        prepare=False,
    )


def test_saved_boundary_work(postgres) -> None:
    pg, _ = postgres
    _monthly(pg)
    pg.execute(
        """INSERT INTO event(t,sample_start,freq_hz,uid,event_key_bytes,recording_id,
                          bandwidth_hz,protocol_id,decoder_id,kind,checked,encrypted)
        SELECT '2025-01-01Z'::timestamptz+i*interval '1 second',i,400000000,
            left(k,32)::uuid,decode(k,'hex'),1+i%100,12500,1,1,'call','passed',false
        FROM (SELECT i,encode(sha256(int8send(i)),'hex') k FROM generate_series(30001,32000) i) a;
        INSERT INTO call(event_id,status,observed_encrypted,observed_available,restricted)
        SELECT id,'ok',false,true,false FROM event WHERE sample_start>30000;
        INSERT INTO viewer.item(key,recording,kind,protocol,freq_hz,t,sample,event,alone)
        SELECT e.event_key,r.uid,'call','example',e.freq_hz,e.t,e.sample_start,e.id,true
        FROM event e JOIN recording r ON r.id=e.recording_id WHERE e.sample_start BETWEEN 30001 AND 30007;
        INSERT INTO viewer.edit(item,kind,subject,source,value)
        SELECT i.id,'boundary','','hand',CASE WHEN p.id IS NULL THEN '"start"'::jsonb
            ELSE jsonb_build_object('key',p.key,'recording',p.recording) END
        FROM viewer.item i LEFT JOIN viewer.item p ON p.sample=i.sample-1 WHERE i.sample>30000;
        ANALYZE hot_event; ANALYZE viewer.item; ANALYZE viewer.edit;""",
        prepare=False,
    )
    calls = [
        n for (n,) in pg.execute("SELECT event FROM viewer.item WHERE sample>30000 ORDER BY sample")
    ]
    assert len(calls) == 7
    assert {row[:2] for row in pg.execute(boundaries._DECISIONS)} == set(
        zip(calls, [None, *calls[:-1]], strict=True)
    )
    plan = pg.execute(
        "EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) " + boundaries._DECISIONS
    ).fetchone()
    assert plan is not None

    def reads(node):
        hits = 0
        if node.get("Relation Name") == "hot_event":
            hits = node["Actual Rows"] * node["Actual Loops"]
        return hits + sum(reads(child) for child in node.get("Plans", []))

    assert 0 < reads(plan[0][0]["Plan"]) < 100, "saved boundaries scanned unrelated calls"


def test_reconcile_recording_work(postgres, monkeypatch: pytest.MonkeyPatch) -> None:
    pg, dsn = postgres
    _monthly(pg)
    # 200 messages at the same time, next to one frame and one call.
    pg.execute("""INSERT INTO viewer.item(key,recording,kind,protocol,freq_hz,t,sample,event,alone)
        SELECT e.event_key,r.uid,e.kind::text,'example',e.freq_hz,e.t,e.sample_start,e.id,true
        FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
        WHERE e.recording_id=1 ON CONFLICT DO NOTHING""")
    numbers = [n for (n,) in pg.execute("SELECT id FROM viewer.item WHERE sample<=202")]
    assert len(numbers) == 202
    execute = AsyncCursor.execute
    frames = 0

    def count(node):
        nonlocal frames
        if node.get("Relation Name", "").startswith("frame_"):
            frames += node["Actual Loops"] * (
                node["Actual Rows"] + node.get("Rows Removed by Filter", 0)
            )
        for child in node.get("Plans", []):
            count(child)

    async def measure(cursor, query, *args, **kwargs):
        if "viewer.item i" in str(query) and "AS lonely" in str(query):
            async with cursor.connection.cursor() as probe:
                await execute(
                    probe, "EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) " + query, *args, **kwargs
                )
                row = await probe.fetchone()
                assert row is not None
                count(row[0][0]["Plan"])
        return await execute(cursor, query, *args, **kwargs)

    async def reconcile():
        async with await AsyncConnection.connect(dsn.read_text()) as conn:
            await items.reconcile(conn, numbers)

    monkeypatch.setattr(AsyncCursor, "execute", measure)
    asyncio.run(reconcile())
    assert pg.execute("""SELECT kind,alone,count(*) FROM viewer.item
        WHERE sample<=202 GROUP BY kind,alone ORDER BY kind""").fetchall() == [
        ("call", True, 1),
        ("frame", True, 1),
        ("message", False, 200),
    ]
    assert 0 < frames < 2000, "link checks scanned unrelated frames"


def test_search_recording_work(postgres, monkeypatch: pytest.MonkeyPatch) -> None:
    pg, dsn = postgres
    _monthly(pg)
    busy, empty = [
        r[0] for r in pg.execute("SELECT uid FROM recording WHERE id IN (1,100) ORDER BY id")
    ]
    execute = AsyncConnection.execute
    visits = 0

    def count(node):
        nonlocal visits
        if node.get("Relation Name") == "hot_event":
            visits += node["Actual Loops"] * (
                node["Actual Rows"] + node.get("Rows Removed by Filter", 0)
            )
        for child in node.get("Plans", []):
            count(child)

    async def measure(conn, query, *args, **kwargs):
        if "INSERT INTO viewer_derived.search_item(" in str(query) or (
            isinstance(query, bytes) and b"DELETE FROM viewer_derived.search_item" in query
        ):
            prefix = "EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) "
            statement = (prefix.encode() if isinstance(query, bytes) else prefix) + query
            cursor = await execute(conn, statement, *args, **kwargs)
            row = await cursor.fetchone()
            assert row is not None, "EXPLAIN returned no plan"
            count(row[0][0]["Plan"])
            return cursor
        return await execute(conn, query, *args, **kwargs)

    async def refresh():
        async with await AsyncConnection.connect(dsn.read_text()) as conn:
            await search_items._recording(conn, busy)
            await search_items._recording(conn, empty)

    monkeypatch.setattr(AsyncConnection, "execute", measure)
    asyncio.run(refresh())
    assert pg.execute("""SELECT recording,kind,note,count(*) FROM viewer_derived.search_item
        GROUP BY 1,2,3 ORDER BY 2,3""").fetchall() == [
        (busy, "call", "example note", 1),
        (busy, "frame", "example note", 1),
        (busy, "message", "example note", 1),
        (busy, "message", None, 199),
    ]
    # Allow several full passes even over frame anchors, never one per returned item.
    assert 0 < visits <= 4 * 30000, "search reread event history per item"

    async def edit():
        nonlocal visits
        async with await AsyncConnection.connect(dsn.read_text()) as conn:
            row = await (
                await conn.execute("SELECT uid FROM radio.event WHERE sample_start=201")
            ).fetchone()
            assert row is not None
            await conn.execute(
                """UPDATE viewer.edit SET value='"changed"' WHERE item IN
                (SELECT id FROM viewer.item WHERE kind='frame' AND recording=%s)""",
                (busy,),
            )
            visits = 0
            await search_items._items(conn, [(busy, row[0])])
            single = visits
            await rules._slots(conn, busy, ["example"], {})
            visits = 0
            await rules._visibility(conn, busy)
            return single, visits

    single, trial = asyncio.run(edit())
    assert pg.execute(
        "SELECT recording,note FROM viewer_derived.search_item WHERE kind='frame'"
    ).fetchall() == [(busy, "changed")]
    # Allow several passes over the 202 events here, not all 4,999 non-frame rows.
    assert 0 < single < 2000, "one edit scanned unrelated history"
    assert 0 < trial < 2000, "one rule scanned unrelated history"

    # Rebuild the two edited frames. A repeated place must not duplicate a row.
    # The message UID belongs to the first recording, not the second.
    places = pg.execute(
        """SELECT recording,left(key,32)::uuid FROM viewer.item
        WHERE kind='frame' ORDER BY sample"""
    ).fetchall()
    message = pg.execute("SELECT uid FROM radio.event WHERE sample_start=1").fetchone()[0]

    async def batch():
        async with await AsyncConnection.connect(dsn.read_text()) as conn:
            await search_items._items(conn, [*places, places[0], (places[1][0], message)])

    visits = 0
    asyncio.run(batch())
    assert pg.execute(
        "SELECT recording,note FROM viewer_derived.search_item WHERE kind='frame' ORDER BY note"
    ).fetchall() == [(busy, "changed"), (places[1][0], "example note")]
    assert 0 < visits < 2000, "batch edits scanned unrelated history"
