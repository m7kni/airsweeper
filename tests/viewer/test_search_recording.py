"""Bound the work of making one recording searchable on a monthly replica."""

import asyncio
import hashlib
from datetime import date, timedelta
from functools import partial

import pytest
from psycopg import AsyncConnection, AsyncCursor, AsyncServerCursor
from psycopg.types.json import Jsonb

from airsweeper import listen_replace, listen_search, listen_store, listen_transcripts
from airsweeper.harvest import evidence, leases, replica
from airsweeper.viewer import embedding, export, joined, migrate, paging, receptions
from airsweeper.viewer.api import calls, collections, messages, resolve
from airsweeper.viewer.edits import boundaries, items
from airsweeper.viewer.query import conversations, search
from airsweeper.viewer.query import match as matching
from airsweeper.viewer.query.filter import Filter
from airsweeper.viewer.query.match import Match
from airsweeper.viewer.query.walk import Clock, Items, Place, bounds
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


@pytest.mark.parametrize("monthly", [False, True])
def test_transcript_upgrade(postgres, monthly) -> None:
    pg, dsn = postgres
    with pg.transaction():
        migrate.apply(pg, "radio", only=[n for n in migrate._scripts("radio") if n < "0104"])
        if monthly:
            replica._dedicated(pg)
            evidence.migrate(pg)
            pg.execute("CALL radio.install_monthly()")
            pg.execute("CALL radio.install_monthly_lookups()")
        else:
            pg.execute(listen_search._sql("indexes"), prepare=False)
        for group in migrate.SCHEMAS:
            migrate.apply(pg, group)
    pg.execute(
        """SET search_path=radio,public;
        INSERT INTO recording(uid,path,start) VALUES(gen_random_uuid(),'example','2025-01-01Z');
        INSERT INTO decoder(name,version) VALUES('example','1');
        INSERT INTO event(t,freq_hz,uid,event_key_bytes,recording_id,decoder_id,kind,checked)
        SELECT r.start,100000,left(k,32)::uuid,decode(k,'hex'),r.id,d.id,'call','none'
        FROM recording r CROSS JOIN decoder d CROSS JOIN (SELECT repeat('ab',32) AS k) value;
        INSERT INTO call(event_id,status,observed_encrypted,observed_available,restricted)
        SELECT id,'ok',false,true,false FROM event""",
        prepare=False,
    )
    (key,) = pg.execute("SELECT event_key FROM event WHERE kind='call'").fetchone()

    def write(model, text):
        reading = listen_transcripts.reading(
            key, model, "1", text, None, "[]", None, None, 1, 1, {}, "2025-01-01Z", "example"
        )
        with pg.transaction():
            pg.execute("SELECT pg_advisory_xact_lock(119323301)")
            listen_transcripts.write(pg, reading)

    write("model-a", "...")
    before = pg.execute("SELECT id,event_id,xmin FROM document").fetchone()
    assert before and pg.execute("SELECT to_regclass('radio.first_words')").fetchone() == (None,)
    initialise = replica.initialise if monthly else listen_search.initialise
    initialise(pg)
    assert pg.execute("SELECT id,event_id,xmin FROM document").fetchone() == before
    given = Filter.read({"has": ["transcript"]})

    async def page_and_arrivals(marker=None):
        async with await AsyncConnection.connect(dsn.read_text()) as conn:
            await conn.execute("SET search_path=radio,public")
            page = await search.page(conn, given)
            if marker:
                assert (await search.count(conn, given, listed=marker))["count"] == 0
                assert (await search.arrivals(conn, given, marker))["count"] == 1
            assert (await search.arrivals(conn, given, page["marker"]))["count"] == 0
            return page

    held = asyncio.run(page_and_arrivals())
    assert not held["items"]
    write("model-b", "lantern")
    fresh = asyncio.run(page_and_arrivals(held["marker"]))
    assert [row["key"] for row in fresh["items"]] == [key]
    write("model-b", "lantern again")
    assert asyncio.run(page_and_arrivals(held["marker"]))["marker"] == fresh["marker"]
    assert pg.execute("SELECT id,event_id FROM document WHERE text @@@ 'lantern'").fetchall() == [
        before[:2]
    ]
    pg.execute("DELETE FROM transcript")
    assert pg.execute("SELECT count(*) FROM first_words").fetchone() == (0,)


def test_transcript_plan(postgres) -> None:
    pg, dsn = postgres
    _monthly(pg)
    pg.execute("""INSERT INTO transcript(event_key,model,version,state,text,attempts,
        priority,settings,run_started,source,digest)
        SELECT event_key,'model-a','1','done','lantern',1,1,'{}',now(),'example','example'
        FROM hot_event WHERE kind='call'""")

    async def plan():
        async with await AsyncConnection.connect(dsn.read_text()) as conn:
            await conn.execute("SET search_path=radio,public")
            match = await matching.compile(conn, Filter.read({"has": ["transcript"]}))
            query = f"""EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON)
                SELECT e.id FROM event e JOIN recording r ON r.id=e.recording_id WHERE {match.where}"""
            row = await (await conn.execute(query.encode(), match.params)).fetchone()
            assert row
            return row[0][0]["Plan"]

    found = asyncio.run(plan())
    assert found["Actual Rows"] == 1
    assert sum(_frame_counts(found)) == 0


def test_page_edge_work(postgres, monkeypatch: pytest.MonkeyPatch) -> None:
    pg, dsn = postgres
    _monthly(pg)
    # The last event number belongs to a frame. The oldest and newest times
    # belong to the other table. The page must include all three boundaries.
    pg.execute("""UPDATE hot_event SET t=t+interval '1 second' *
        CASE WHEN sample_start=1 THEN -1 ELSE 1 END WHERE sample_start IN (1,2)""")
    expected = pg.execute("SELECT min(t),max(t),max(id) FROM event").fetchone()
    execute = AsyncConnection.execute
    work = 0

    def reads(node):
        own = node["Actual Loops"] * (node["Actual Rows"] + node.get("Rows Removed by Filter", 0))
        return own + sum(reads(child) for child in node.get("Plans", []))

    async def measure(conn, query, *args, **kwargs):
        nonlocal work
        plan = await execute(
            conn, "EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) " + query, *args, **kwargs
        )
        row = await plan.fetchone()
        assert row is not None
        work += reads(row[0][0]["Plan"])
        return await execute(conn, query, *args, **kwargs)

    async def page():
        async with await AsyncConnection.connect(dsn.read_text()) as conn:
            await conn.execute("SET search_path=radio,public")
            monkeypatch.setattr(AsyncConnection, "execute", measure)
            first = await paging.page(conn, limit=1)
            marker = paging._open(first.marker).marker
            edges = await bounds(conn, Match(Filter(), marker))
            assert edges is not None
            newest, oldest = edges
            return oldest, newest.t - timedelta(microseconds=1), marker

    assert asyncio.run(page()) == expected
    assert 0 < work < 500, "page boundaries scanned unrelated events"


def _frame_counts(node, tables=("frame_",)):
    if node.get("Relation Name", "").startswith(tables):
        yield node["Actual Loops"] * (node["Actual Rows"] + node.get("Rows Removed by Filter", 0))
    for child in node.get("Plans", []):
        yield from _frame_counts(child, tables)


def test_message_window_work(postgres, monkeypatch: pytest.MonkeyPatch) -> None:
    pg, dsn = postgres
    _monthly(pg)
    # All 25,001 frames are older than this window. Only one message is in it.
    pg.execute("UPDATE hot_event SET t=t+interval '2 hours' WHERE sample_start=1")
    latest = pg.execute("SELECT t,id FROM hot_event WHERE sample_start=1").fetchone()
    assert latest is not None
    start, event = latest
    execute = AsyncConnection.execute
    scanned = []

    async def measure(conn, query, *args, **kwargs):
        if isinstance(query, bytes) and b"UNION ALL" in query:
            plan = await execute(
                conn, b"EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) " + query, *args, **kwargs
            )
            row = await plan.fetchone()
            assert row is not None
            scanned.extend(_frame_counts(row[0][0]["Plan"]))
        return await execute(conn, query, *args, **kwargs)

    async def read():
        async with await AsyncConnection.connect(dsn.read_text()) as conn:
            await conn.execute("SET search_path=radio,public")
            match = await matching.compile(conn, Filter(message_group="messages"), None)
            monkeypatch.setattr(AsyncConnection, "execute", measure)
            source = Items(match, start - timedelta(hours=2), timedelta(minutes=5))
            rows, _ = await source.step(conn, Place(start + timedelta(seconds=1)), 10, Clock(5))
            return [row.event for row in rows]

    assert asyncio.run(read()) == [event]
    assert scanned and sum(scanned) < 500, "message window read old frames"


def test_message_preview_work(postgres, monkeypatch: pytest.MonkeyPatch) -> None:
    pg, dsn = postgres
    _monthly(pg)
    selected = pg.execute("""SELECT e.event_key,r.uid FROM event e JOIN recording r
        ON r.id=e.recording_id WHERE e.kind='message' ORDER BY e.id LIMIT 50""").fetchall()
    rows = [
        {"key": key, "recording": rec.hex, "type": "example", "title": "Example"}
        for key, rec in selected
    ]
    execute = AsyncCursor.execute
    scanned = []

    async def measure(cursor, query, values):
        plan = pg.execute(b"EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) " + query, values)
        scanned.extend(_frame_counts(plan.fetchone()[0][0]["Plan"]))
        return await execute(cursor, query, values)

    async def read():
        async with await AsyncConnection.connect(dsn.read_text()) as conn:
            await conn.execute("SET search_path=radio,public")
            monkeypatch.setattr(AsyncCursor, "execute", measure)
            await messages._previews(conn, rows, "messages")

    asyncio.run(read())
    assert len(rows) == 50 and all(row["text_state"] == "absent" for row in rows)
    assert scanned and sum(scanned) < 500, "message previews scanned unrelated frames"


def _measure_events(monkeypatch, scanned: dict[str, int], step) -> None:
    """Add up the events that each step reads, frames or not, from the plan of every query."""
    plain, named = AsyncCursor.execute, AsyncServerCursor.execute

    async def explain(cursor, query, args, kwargs):
        text = query.decode() if isinstance(query, bytes) else str(query)
        if "event" in text and text.startswith(("SELECT", "WITH")):
            async with cursor.connection.cursor() as probe:
                analyse = f"EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) {text}".encode()
                await plain(probe, analyse, *args, **kwargs)
                row = await probe.fetchone()
                assert row is not None
                name = step()
                work = sum(_frame_counts(row[0][0]["Plan"], ("frame_", "hot_event")))
                scanned[name] = scanned.get(name, 0) + work

    async def measure(cursor, query, *args, **kwargs):
        await explain(cursor, query, args, kwargs)
        return await plain(cursor, query, *args, **kwargs)

    async def measure_named(cursor, query, *args, **kwargs):
        await explain(cursor, query, args, kwargs)
        return await named(cursor, query, *args, **kwargs)

    monkeypatch.setattr(AsyncServerCursor, "execute", measure_named)
    monkeypatch.setattr(AsyncCursor, "execute", measure)


def test_conversation_work(postgres, monkeypatch: pytest.MonkeyPatch) -> None:
    pg, dsn = postgres
    _monthly(pg)
    # Twelve grouped calls in threes, where the last of each group is a copy, and one call alone.
    pg.execute(
        """INSERT INTO event(t,sample_start,freq_hz,uid,event_key_bytes,recording_id,
                          bandwidth_hz,protocol_id,decoder_id,kind,checked,encrypted)
        SELECT '2025-01-01Z'::timestamptz+i%100*interval '1 second',i,400000000,
            left(k,32)::uuid,decode(k,'hex'),1,12500,1,1,'call','passed',false
        FROM (SELECT i,encode(sha256(int8send(i)),'hex') k FROM generate_series(30000,30011) i) a;
        INSERT INTO call(event_id,status,observed_encrypted,observed_available,restricted)
        SELECT id,'ok',false,true,false FROM event WHERE kind='call' AND sample_start>=30000;
        INSERT INTO conversations(id,version,start_utc,end_utc,reason,uncertain)
        SELECT 'group '||g,1,'2025-01-01Z','2025-01-01Z','example',0 FROM generate_series(0,3) g;
        INSERT INTO conversation_members(conversation,ordinal,call,copy_of)
        SELECT 'group '||(sample_start-30000)/3,sample_start%3,id,
            CASE WHEN sample_start%3=2 THEN id-1 END
        FROM event WHERE kind='call' AND sample_start>=30000;
        ANALYZE hot_event; ANALYZE conversation_members;""",
        prepare=False,
    )
    keys = [
        key
        for (key,) in pg.execute(
            "SELECT event_key FROM event WHERE kind='call' ORDER BY t DESC,sample_start DESC"
        )
    ]
    [[recording]] = pg.execute("SELECT uid FROM recording WHERE id=1").fetchall()
    scanned: dict[str, int] = {}
    step = ""

    async def read():
        nonlocal step
        async with await AsyncConnection.connect(dsn.read_text()) as conn:
            await conn.execute("SET search_path=radio,public")
            _measure_events(monkeypatch, scanned, lambda: step)
            step, cards, after = "list", [], None
            while True:
                page = await conversations.page(conn, Filter(), after, limit=2)
                cards += page["items"]
                if not (after := page["after"]):
                    break
            step = "count"
            given = Filter(kinds=("call",), types=("example",))
            total = (await conversations.count(conn, given))["count"]
            step = "freeze"
            frozen = (await conversations.freeze(conn, Filter()))[1]
            step = "panel"
            panel = await calls.conversation(conn, keys[1], recording)
            step = "playback"
            turns = await joined.turns(conn, keys[1], recording.hex)
            return cards, total, frozen, panel, turns

    cards, total, frozen, panel, turns = asyncio.run(read())
    assert [(card["calls"], card["matching"], len(card["members"])) for card in cards] == [
        *[(2, 2, 2)] * 4,
        (1, 1, 1),
    ]
    assert total == 5
    assert frozen == 9
    assert [call["key"] for call in panel["calls"]] == keys[2::-1]
    assert [call["copy_of"] for call in panel["calls"]] == [None, None, keys[1]]
    assert [turn[0] for turn in turns] == [keys[2], keys[1]]
    assert set(scanned) >= {"list", "freeze", "panel", "playback"}
    assert {name: work for name, work in scanned.items() if work >= 500} == {}


def test_list_work_by_id(postgres, monkeypatch: pytest.MonkeyPatch) -> None:
    pg, dsn = postgres
    _monthly(pg)
    # One party is on three of the 25,001 frames. Four other items have a note.
    pg.execute(
        """INSERT INTO party(scheme,value) VALUES ('example','RARE');
        INSERT INTO event_party SELECT f.id,p.id,'device',f.t FROM frame f,party p
        WHERE p.value='RARE' AND f.sample_start IN (6000,7000,8000);
        INSERT INTO viewer_derived.reception(recording,key,signature,evidence,t)
        SELECT r.uid,e.event_key,'example','words',e.t FROM event e
        JOIN recording r ON r.id=e.recording_id WHERE e.sample_start IN (1,300);
        ANALYZE event_party; ANALYZE viewer.item; ANALYZE viewer.edit;""",
        prepare=False,
    )
    places = {
        sample: (key, recording)
        for sample, key, recording in pg.execute(
            """SELECT e.sample_start,e.event_key,r.uid FROM event e JOIN recording r
            ON r.id=e.recording_id WHERE e.sample_start IN (1,201,202,300,5001,6000,7000,8000)"""
        )
    }
    rare = [places[n] for n in (6000, 7000, 8000)]
    scanned: dict[str, int] = {}
    step = ""

    async def read():
        nonlocal step
        async with await AsyncConnection.connect(dsn.read_text()) as conn:
            await conn.execute("SET search_path=radio,public")
            _measure_events(monkeypatch, scanned, lambda: step)
            step = "identity"
            who = Filter.read({"identities": [{"id": "example::RARE"}], "kinds": ["frame"]})
            named = (await search.page(conn, who))["items"]
            step = "notes"
            noted = (await search.page(conn, Filter(has=("note",))))["items"]
            step = "export"
            chosen = await export.fix(
                conn, [{"key": key, "recording": uid.hex} for key, uid in rare]
            )
            step = "receptions"
            first = "SELECT id FROM event WHERE sample_start=1 AND kind='message'"
            links = await receptions.links(conn, first)
            async with conn.cursor() as cursor:
                await cursor.execute(f"SELECT key FROM ({links}) x".encode())
                heard = await cursor.fetchall()
            return named, noted, chosen, heard

    named, noted, chosen, heard = asyncio.run(read())
    assert {one["key"] for one in named} == {key for key, _ in rare}
    assert {one["key"] for one in noted} == {places[n][0] for n in (1, 201, 202, 5001)}
    assert chosen
    assert {key for (key,) in heard} == {places[n][0] for n in (1, 300)}
    assert set(scanned) == {"identity", "notes", "export", "receptions"}
    assert {name: work for name, work in scanned.items() if work >= 500} == {}


def test_saved_key_work(postgres, monkeypatch: pytest.MonkeyPatch) -> None:
    pg, dsn = postgres
    _monthly(pg)
    pg.execute(
        """INSERT INTO document(event_id,part,t,freq_hz,protocol_id,text,text_hash)
        SELECT id,'message',t,freq_hz,protocol_id,'please bring the invented parcel to door '||sample_start,uid
        FROM event WHERE kind='message' AND sample_start<=20;
        ANALYZE document; ANALYZE viewer.item; ANALYZE viewer.edit;""",
        prepare=False,
    )
    places = {
        sample: (key, recording)
        for sample, key, recording in pg.execute(
            """SELECT e.sample_start,e.event_key,r.uid FROM event e JOIN recording r
            ON r.id=e.recording_id WHERE e.sample_start IN (1,201,6000)"""
        )
    }
    [[passage]] = pg.execute("SELECT id FROM event WHERE sample_start=7 AND kind='message'")
    digest = hashlib.sha256(b"please bring the invented parcel to door 7").digest()
    options = {"speech": False, "allowed": ["example"], "model": "example", "dimensions": 3}
    other = places[1][1]
    links = [places[1], (places[201][0][:32], places[201][1]), (places[6000][0], other)]
    scanned: dict[str, int] = {}
    step = ""

    async def read():
        nonlocal step
        async with await AsyncConnection.connect(dsn.read_text()) as conn:
            await conn.execute("SET search_path=radio,public")
            _measure_events(monkeypatch, scanned, lambda: step)
            step = "one passage"
            one = embedding.passages(conn, options, candidates={digest: passage})
            texts = [row["text"] async for row in one]
            step = "all passages"
            total = len([row["text"] async for row in embedding.passages(conn, options)])
            step = "resolve"
            answers = await resolve._resolve(conn, links)
            step = "labels"
            asked = [{"key": key, "recording": uid.hex} for key, uid in places.values()]
            labels = await collections._labels(conn, asked)
            step = "edited frames"
            edited = await search._edited_frames(conn, Filter())
            return texts, total, answers, labels, edited

    texts, total, answers, labels, edited = asyncio.run(read())
    assert (texts, total) == (["please bring the invented parcel to door 7"], 20)
    assert [answers[link]["status"] for link in links] == ["current", "current", "moved"]
    assert [answers[link]["key"] for link in links] == [places[n][0] for n in (1, 201, 6000)]
    assert set(labels) == set(places.values())
    assert edited == 2
    assert set(scanned) >= {"one passage", "all passages", "resolve", "labels", "edited frames"}
    assert {name: work for name, work in scanned.items() if work >= 500} == {}


def test_copy_mark_work(postgres) -> None:
    pg, _ = postgres
    _monthly(pg)
    # Ten calls with audio. The first three have a saved encryption mark.
    pg.execute(
        """INSERT INTO event(t,sample_start,freq_hz,uid,event_key_bytes,recording_id,
                          protocol_id,decoder_id,kind,checked,encrypted)
        SELECT '2025-01-01Z',i,400000000,left(k,32)::uuid,decode(k,'hex'),1,1,1,'call','passed',false
        FROM (SELECT i,encode(sha256(int8send(i)),'hex') k FROM generate_series(40000,40009) i) a;
        INSERT INTO call(event_id,status,mp3,observed_encrypted,observed_available,restricted)
        SELECT id,'ok','invented.mp3',false,true,false FROM event WHERE sample_start>=40000;
        INSERT INTO encrypted_copy(recording,event_key,status,encrypted)
        SELECT r.uid,e.event_key,'unknown',true FROM event e JOIN recording r ON r.id=e.recording_id
        WHERE e.sample_start BETWEEN 40000 AND 40002;
        ANALYZE hot_event; ANALYZE call; ANALYZE encrypted_copy;""",
        prepare=False,
    )
    calls_given = [
        event
        for (event,) in pg.execute(
            "SELECT id FROM event WHERE sample_start>=40000 ORDER BY sample_start"
        )
    ]
    # Rows read from the event tables. Compare two readings: the first one can
    # still hold counts from the setup.
    rows_read = """SELECT sum(seq_tup_read+coalesce(idx_tup_fetch,0)) FROM pg_stat_xact_user_tables
        WHERE schemaname='radio' AND relname ~ '^(hot_event|frame|archived_fact)'"""
    with pg.transaction():
        [(before,)] = pg.execute(rows_read).fetchall()
        pg.execute("SELECT encrypted_copy_mark(%s::bigint[])", (calls_given,))
        [(after,)] = pg.execute(rows_read).fetchall()
    assert (
        pg.execute(
            """SELECT e.encrypted,c.status,c.mp3 FROM event e JOIN call c ON c.event_id=e.id
        WHERE e.sample_start>=40000 ORDER BY e.sample_start"""
        ).fetchall()
        == [(True, "encrypted-skip", None)] * 3 + [(False, "ok", "invented.mp3")] * 7
    )
    assert (
        pg.execute("SELECT status,mp3,encrypted FROM encrypted_copy").fetchall()
        == [("ok", "invented.mp3", False)] * 3
    )
    assert after - before < 500, "copy marks read unrelated events"


# Rows read from the event tables. Compare two readings in one transaction: the
# first one can still hold counts from the setup.
_EVENT_ROWS = """SELECT sum(seq_tup_read+coalesce(idx_tup_fetch,0)) FROM pg_stat_xact_user_tables
    WHERE schemaname='radio' AND relname ~ '^(hot_event|frame|archived_fact)'"""


def _event_rows(pg, work) -> int:
    with pg.transaction():
        [(before,)] = pg.execute(_EVENT_ROWS).fetchall()
        work()
        [(after,)] = pg.execute(_EVENT_ROWS).fetchall()
    return after - before


def _new_calls(pg, count: int) -> list[tuple[int, str]]:
    """Add call events after the monthly fixture, without their call rows."""
    pg.execute(
        """INSERT INTO event(t,sample_start,freq_hz,uid,event_key_bytes,recording_id,
                          protocol_id,decoder_id,kind,checked,encrypted)
        SELECT '2025-01-01Z',i,400000000,left(k,32)::uuid,decode(k,'hex'),1,1,1,'call','passed',false
        FROM (SELECT i,encode(sha256(int8send(i)),'hex') k
              FROM generate_series(40000,40000+%s-1) i) a""",
        (count,),
    )
    pg.execute("ANALYZE hot_event")
    return pg.execute(
        "SELECT id,event_key FROM event WHERE sample_start>=40000 ORDER BY sample_start"
    ).fetchall()


def test_member_change_work(postgres) -> None:
    pg, _ = postgres
    _monthly(pg)
    ids = [event for event, _ in _new_calls(pg, 10)]
    # This one is already the next day in London.
    pg.execute("UPDATE event SET t='2025-06-30T23:30Z' WHERE id=%s", (ids[0],))
    pg.execute(
        """INSERT INTO call(event_id,status,observed_encrypted,observed_available,restricted)
        SELECT unnest(%s::bigint[]),'ok',false,true,false""",
        (ids,),
    )
    pg.execute("INSERT INTO conversations(id,version,reason,uncertain) VALUES ('example',1,'x',0)")
    days = [(date(2025, 1, 1),), (date(2025, 7, 1),)]
    work = {}
    for name, statement, params in (
        (
            "insert",
            """INSERT INTO conversation_members(conversation,ordinal,call)
            SELECT 'example',o,i FROM unnest(%s::bigint[]) WITH ORDINALITY a(i,o)""",
            (ids,),
        ),
        ("update", "UPDATE conversation_members SET speaker='example'", ()),
        ("delete", "DELETE FROM conversation_members", ()),
    ):
        pg.execute("DELETE FROM dirty_day")
        pg.execute("DELETE FROM regroup")
        work[name] = _event_rows(pg, partial(pg.execute, statement, params))
        assert pg.execute("SELECT day FROM dirty_day ORDER BY day").fetchall() == days
    # A lost membership asks for its recording to be grouped again.
    assert pg.execute("SELECT recording_id FROM regroup").fetchall() == [(1,)]
    assert {name: rows for name, rows in work.items() if rows >= 500} == {}


def test_arrived_call_reading_work(postgres) -> None:
    pg, _ = postgres
    _monthly(pg)
    # Enough calls and encrypted events that a plain join reads the frame tables.
    calls_given = _new_calls(pg, 5000)
    arrived = calls_given[:100]
    keys = [key for _, key in arrived]
    saved = _event_rows(
        pg,
        partial(
            pg.execute,
            """INSERT INTO transcript(event_key,model,version,state,text,attempts,priority,settings,
                                     run_started,source,digest)
            SELECT k,'example','1','done','invented words',1,1,'{}',now(),'example','example'
            FROM unnest(%s::text[]) k""",
            (keys,),
        ),
    )
    assert pg.execute("SELECT count(*) FROM document WHERE part='transcript'").fetchone() == (100,)
    # Three of the calls that arrive are encrypted, and so are others that do not.
    secret = [event for event, _ in arrived[:3] + calls_given[100::50]]
    pg.execute("UPDATE hot_event SET encrypted=true WHERE id=ANY(%s)", (secret,))
    pg.execute("ANALYZE hot_event; ANALYZE transcript", prepare=False)
    work = _event_rows(
        pg,
        lambda: pg.execute(
            """INSERT INTO call(event_id,status,observed_encrypted,observed_available,restricted)
            SELECT unnest(%s::bigint[]),'ok',false,true,false""",
            ([event for event, _ in arrived],),
        ),
    )
    assert pg.execute("SELECT event_key FROM transcript ORDER BY event_key").fetchall() == sorted(
        (key,) for _, key in arrived[3:]
    )
    assert pg.execute("SELECT count(*) FROM document WHERE part='transcript'").fetchone() == (97,)
    assert saved < 1000, "saved readings read unrelated events"
    assert work < 1000, "arriving calls read unrelated events"


def test_saved_text_load_work(postgres) -> None:
    pg, _ = postgres
    _monthly(pg)
    # Text from an earlier release, which a load puts back on its call.
    keys = [listen_store._key("example", i) for i in range(2)]
    pg.execute(
        """INSERT INTO harvest_transcript(event_key,body,body_hash)
        SELECT k,'invented words',md5(k)::uuid FROM unnest(%s::text[]) k""",
        (keys,),
    )
    first, second = [
        rid
        for (rid,) in pg.execute(
            """INSERT INTO recording(uid,path,start) VALUES
            (md5('new 1')::uuid,'/invented/new1','2025-01-01Z'),
            (md5('new 2')::uuid,'/invented/new2','2025-01-01Z') RETURNING id"""
        )
    ]
    body = {"encrypted": 0, "observed_encrypted": False, "observed_available": True}

    def reader() -> None:
        call = listen_replace.Event(
            keys[0], "example", "call", "2025-01-01T01:00:00Z", 400000000, body, {}
        )
        listen_replace.replace_reader(pg, first, 1, [call])

    def sealed() -> None:
        listen_replace._prepare(pg)
        pg.execute(
            """INSERT INTO pg_temp.incoming(uid,digest,rid,protocol,reader,version,kind,event_key,t,hz,v,f)
            VALUES(%s,'example',%s,'example','example','1','call',%s,'2025-01-01T01:00:00Z',
                   400000000,%s,'{}')""",
            (keys[1][:32], second, keys[1], Jsonb(body)),
        )
        listen_search._replace_recording(pg, "example", second, "example", False)

    work = {"reader": _event_rows(pg, reader), "sealed": _event_rows(pg, sealed)}
    assert pg.execute(
        """SELECT e.recording_id,d.text FROM document d JOIN event e ON e.id=d.event_id
        WHERE e.recording_id=ANY(%s) ORDER BY 1""",
        ([first, second],),
    ).fetchall() == [(first, "invented words"), (second, "invented words")]
    assert {name: rows for name, rows in work.items() if rows >= 500} == {}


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


def _reconcile_work(dsn, monkeypatch, numbers):
    execute = AsyncCursor.execute
    frames = bitmap = 0

    def count(node):
        nonlocal frames, bitmap
        if node["Node Type"] == "Bitmap Index Scan":
            bitmap += node["Actual Loops"] * node["Actual Rows"]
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
    return frames, bitmap


def test_frame_links_after_a_move(postgres, monkeypatch: pytest.MonkeyPatch) -> None:
    pg, dsn = postgres
    _monthly(pg)
    # Both ends of the inclusive window, a clear move, two candidates and a missing item.
    pg.execute(
        """INSERT INTO event(t,sample_start,freq_hz,uid,event_key_bytes,recording_id,
                          bandwidth_hz,protocol_id,decoder_id,kind,checked,encrypted)
        SELECT '2025-01-01Z'::timestamptz+ms*interval '1 millisecond',i,400012500,
            left(k,32)::uuid,decode(k,'hex'),1,12500,1,1,'frame','passed',false
        FROM (SELECT i,ms,encode(sha256(int8send(i::bigint)),'hex') k
            FROM (VALUES (31001,1000),(31002,1500),(31003,2001),(31004,3000),(31005,3300))
                x(i,ms)) a;
        INSERT INTO viewer.item(key,recording,kind,protocol,freq_hz,t,sample,event,alone)
        SELECT e.event_key,r.uid,'frame','example',e.freq_hz,e.t,e.sample_start,e.id,true
        FROM event e JOIN recording r ON r.id=e.recording_id WHERE e.sample_start IN (31001,31002);
        INSERT INTO viewer.item(key,recording,kind,protocol,freq_hz,t,sample,event,alone)
        SELECT encode(sha256(int8send(i::bigint)),'hex'),r.uid,'frame','example',400012500,
            r.start+ms*interval '1 millisecond',i,0,true
        FROM recording r CROSS JOIN (VALUES (32001,2100),(32002,3100),(32003,4000)) x(i,ms)
        WHERE r.id=1;""",
        prepare=False,
    )
    numbers = [n for (n,) in pg.execute("SELECT id FROM viewer.item WHERE sample>30000")]
    _reconcile_work(dsn, monkeypatch, numbers)
    assert pg.execute("""SELECT sample,state,alone FROM viewer.item WHERE sample>30000
        ORDER BY sample""").fetchall() == [
        (31001, "linked", False),
        (31002, "linked", False),
        (31003, "linked", True),
        (32002, "look", True),
        (32003, "look", True),
    ]
    assert pg.execute("""SELECT before->>'sample',after->>'sample' FROM viewer.change
        WHERE kind='link'""").fetchall() == [("32001", "31003")]


def test_edited_frame_work(postgres, monkeypatch: pytest.MonkeyPatch) -> None:
    pg, dsn = postgres
    _monthly(pg)
    pg.execute(
        """INSERT INTO event(t,sample_start,freq_hz,uid,event_key_bytes,recording_id,
                          bandwidth_hz,protocol_id,decoder_id,kind,checked,encrypted)
        SELECT '2025-01-01Z'::timestamptz+i*interval '70 milliseconds',i,400012500+12500*(i%40),
            left(k,32)::uuid,decode(k,'hex'),1+(i-30001)/5000,12500,1,1,'frame','passed',false
        FROM (SELECT i,encode(sha256(int8send(i)),'hex') k FROM generate_series(30001,180000) i) a;
        INSERT INTO viewer.item(key,recording,kind,protocol,freq_hz,t,sample,event,alone)
        SELECT e.event_key,r.uid,'frame','example',e.freq_hz,e.t,e.sample_start,e.id,false
        FROM event e JOIN recording r ON r.id=e.recording_id
        WHERE e.recording_id=1 AND e.sample_start BETWEEN 30001 AND 30100;
        ANALYZE viewer.item;""",
        prepare=False,
    )
    pg.execute("VACUUM (ANALYZE) frame")
    numbers = [n for (n,) in pg.execute("SELECT id FROM viewer.item WHERE sample>30000")]
    assert len(numbers) == 100
    frames, bitmap = _reconcile_work(dsn, monkeypatch, numbers)
    assert pg.execute(
        "SELECT count(*) FROM viewer.item WHERE sample>30000 AND alone"
    ).fetchone() == (100,)
    assert 0 < frames + bitmap < 5000, "neighbour checks rescanned the recording"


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
    frames, _ = _reconcile_work(dsn, monkeypatch, numbers)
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
