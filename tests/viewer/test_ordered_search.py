"""Search pages on an invented monthly catalogue with more copies than a page can hold."""

import asyncio

import pytest
from psycopg import AsyncConnection, AsyncCursor, errors

from airsweeper.viewer.query import Filter, search
from airsweeper.viewer.query.walk import Clock
from airsweeper.viewer.refresh import search_items
from tests.viewer.test_search import ask, client, world
from tests.viewer.test_search_recording import _monthly

__all__ = ["client", "world"]
pytest_plugins = ["tests.test_listen_search"]


def catalogue(pg):
    _monthly(pg)
    pg.execute(
        """INSERT INTO event(t,sample_start,freq_hz,uid,event_key_bytes,recording_id,
                bandwidth_hz,protocol_id,decoder_id,kind,checked,encrypted,seconds,snr_db)
        SELECT '2025-01-01Z'::timestamptz+i%13*interval '1 second',i,401000000+i%3,
            left(k,32)::uuid,decode(k,'hex'),1,12500,1,1,'call','passed',false,20-i%9,i%5
        FROM (SELECT i,encode(sha256(int8send(i)),'hex') k FROM generate_series(40000,42047) i) a;
        INSERT INTO call(event_id,status,observed_encrypted,observed_available,restricted,audio_seconds)
        SELECT id,'ok',false,true,false,CASE WHEN sample_start%10<2 THEN 0.1 ELSE 1+sample_start%9 END
        FROM event WHERE kind='call' AND sample_start>=40000;
        INSERT INTO conversations(id,version,start_utc,end_utc,reason,uncertain)
        VALUES ('example',1,'2025-01-01Z','2025-01-01Z','example',0);
        INSERT INTO conversation_members(conversation,ordinal,call,copy_of)
        SELECT 'example',sample_start,id,CASE WHEN sample_start%2=1 THEN id-1 END
        FROM event WHERE kind='call' AND sample_start>=40000;
        ANALYZE hot_event; ANALYZE call; ANALYZE conversation_members;""",
        prepare=False,
    )


def test_longest_batch(postgres, monkeypatch: pytest.MonkeyPatch) -> None:
    pg, dsn = postgres
    catalogue(pg)
    execute = AsyncCursor.execute
    ranked = []

    def inspect(node):
        if node["Node Type"] == "WindowAgg":
            ranked.append(node["Actual Rows"] * node["Actual Loops"])
        for child in node.get("Plans", []):
            inspect(child)

    async def measure(cursor, query, *args, **kwargs):
        if isinstance(query, bytes) and b"conversation_members" in query:
            async with cursor.connection.cursor() as probe:
                await execute(
                    probe, b"EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) " + query, *args, **kwargs
                )
                inspect((await probe.fetchone())[0][0]["Plan"])
        return await execute(cursor, query, *args, **kwargs)

    async def read():
        async with await AsyncConnection.connect(dsn.read_text()) as conn:
            await conn.execute("SET search_path=radio,public")
            monkeypatch.setattr(AsyncCursor, "execute", measure)
            return await search.page(
                conn, Filter(call_visibility="visible"), sort="longest", limit=10, seconds=5
            )

    first = asyncio.run(read())
    assert sum(ranked) < 1000, "ranked unrelated call tunings before the page limit"
    expected = pg.execute("""SELECT e.event_key FROM event e JOIN call c ON c.event_id=e.id
        WHERE e.kind='call' AND e.sample_start>=40000 AND e.sample_start%2=0 AND c.audio_seconds>=1
        ORDER BY c.audio_seconds DESC,e.t DESC,e.uid DESC LIMIT 10""").fetchall()
    assert [item["key"] for item in first["items"]] == [key for (key,) in expected]
    assert first["after"] and first["searched_back_to"] is None


ORDERS = ("newest", "oldest", "longest", "shortest", "frequency", "strongest")


def test_visible_orders(postgres) -> None:
    pg, dsn = postgres
    catalogue(pg)
    pg.execute("""UPDATE hot_event SET seconds=99,encrypted=true,fields='{"time_basis":"elapsed"}'
        WHERE kind='call' AND sample_start=202""")
    expected = pg.execute("""SELECT e.event_key,c.audio_seconds,e.freq_hz,e.snr_db,e.sample_start
        FROM event e JOIN call c ON c.event_id=e.id
        WHERE e.kind='call' AND (e.sample_start=202 OR e.sample_start%10>=2)
        ORDER BY e.t DESC,e.uid DESC""").fetchall()
    recording = pg.execute("SELECT uid FROM recording WHERE id=1").fetchone()[0]

    async def read():
        async with await AsyncConnection.connect(dsn.read_text()) as conn:
            await conn.execute("SET search_path=radio,public")
            await search_items._recording(conn, recording)
            # Only the copy of one pair has the common word. It must now keep its own position.
            await conn.execute("""UPDATE viewer_derived.search_item SET title='different'
                WHERE event=(SELECT id FROM event WHERE kind='call' AND sample_start=40002)""")
            # Initially only the copy has speech in one pair; neither does in the next.
            document = """INSERT INTO document(event_id,part,t,freq_hz,protocol_id,text,text_hash)
                SELECT id,'transcript',t,freq_hz,protocol_id,'a lantern',md5('a lantern')::uuid
                FROM event WHERE kind='call' AND sample_start>=40000 AND sample_start"""
            await conn.execute((document + " NOT IN (40002,40004,40005)").encode())
            for extra in ({}, {"words": [{"text": "example"}]}, {"has": ["transcript"]}):
                given = Filter.read({"call_visibility": "visible", **extra})
                for sort in ORDERS:
                    wanted = [
                        row
                        for row in expected
                        if (row[4] % 2 == 0) != (bool(extra) and row[4] in (40002, 40003))
                        and not (given.has and row[4] in (202, 40004))
                    ]
                    if sort == "oldest":
                        wanted.reverse()
                    elif sort == "frequency":
                        wanted.sort(key=lambda row: row[2])
                    elif sort != "newest":
                        column = 3 if sort == "strongest" else 1
                        sign = 1 if sort == "shortest" else -1
                        wanted.sort(
                            key=lambda row: (row[column] is None, sign * (row[column] or 0))
                        )
                    after, rows = None, []
                    async with conn.transaction(force_rollback=True):
                        for index in range(30):
                            page = await search.page(conn, given, after, limit=179, sort=sort)
                            if index == 0:
                                marker = page["marker"]
                                if given.has:
                                    # Later words must not change the winner or add a transmission.
                                    await conn.execute(
                                        (document + " IN (40002,40004,40005)").encode()
                                    )
                            assert page["marker"] == marker
                            if given.has:
                                assert all(item["transcript"] == "done" for item in page["items"])
                            rows.extend((item["key"], item["seconds"]) for item in page["items"])
                            if sort not in ("newest", "oldest"):
                                assert page["searched_back_to"] is None
                            if not (after := page["after"]):
                                break
                    assert page["complete"], (extra, sort)
                    assert rows == [row[:2] for row in wanted], (extra, sort)

    asyncio.run(read())


def test_cancelled_batch(postgres, monkeypatch: pytest.MonkeyPatch) -> None:
    pg, dsn = postgres
    catalogue(pg)
    execute = AsyncCursor.execute
    batches = 0

    async def interrupt(cursor, query, *args, **kwargs):
        nonlocal batches
        if isinstance(query, bytes) and b"conversation_members" in query:
            batches += 1
            if batches == 2:
                raise errors.QueryCanceled()
        return await execute(cursor, query, *args, **kwargs)

    async def read():
        async with await AsyncConnection.connect(dsn.read_text()) as conn:
            await conn.execute("SET search_path=radio,public")
            given = Filter(call_visibility="visible")
            # Earliest ID of each pair wins. The raw batch has fewer winners than requested.
            monkeypatch.setattr(AsyncCursor, "execute", interrupt)
            first = await search.page(conn, given, sort="oldest", limit=100)
            assert 0 < len(first["items"]) < 100 and first["after"]
            second = await search.page(conn, given, first["after"], sort="oldest", limit=100)
            expected = pg.execute("""SELECT event_key FROM event WHERE kind='call'
                AND (sample_start=202 OR (sample_start%2=0 AND sample_start%10>=2))
                ORDER BY t,uid LIMIT 200""").fetchall()
            actual = first["items"] + second["items"]
            assert len(actual) == len(first["items"]) + 100
            assert [item["key"] for item in actual] == [key for (key,) in expected[: len(actual)]]

    asyncio.run(read())


def test_cancelled_first_sort(postgres, monkeypatch: pytest.MonkeyPatch) -> None:
    """A cancelled sort has no safe result until the remaining ID ranges have been read."""
    pg, dsn = postgres
    catalogue(pg)
    execute = AsyncCursor.execute
    expired, cancel = False, True

    async def interrupt(cursor, query, *args, **kwargs):
        nonlocal expired, cancel
        if isinstance(query, bytes) and b"c.audio_seconds" in query and b"ORDER BY" in query:
            if cancel:
                cancel = False
                raise errors.QueryCanceled()
            expired = True
        return await execute(cursor, query, *args, **kwargs)

    async def read():
        nonlocal expired
        async with await AsyncConnection.connect(dsn.read_text()) as conn:
            await conn.execute("SET search_path=radio,public")
            given = Filter(call_visibility="visible")
            expected = await search.page(conn, given, sort="longest", limit=5)
            with monkeypatch.context() as patch:
                patch.setattr(Clock, "left", property(lambda _: 0 if expired else 5))
                patch.setattr(AsyncCursor, "execute", interrupt)
                first = await search.page(conn, given, sort="longest", limit=5)
                assert not first["items"] and first["after"]
                expired = False
                second = await search.page(conn, given, first["after"], sort="longest", limit=5)
                assert not second["items"] and second["after"] != first["after"]
            resumed = await search.page(conn, given, second["after"], sort="longest", limit=5)
            assert resumed["items"] == expected["items"]

    asyncio.run(read())


def test_edge_and_echo(client, world) -> None:
    assert ask(client)["sort"] == ask(client, sort="-t")["sort"] == "newest"
    given = {"call_visibility": "visible"}
    first = ask(client, filter=given, sort="shortest", limit=1)
    assert first["sort"] == "shortest"
    ask(client, filter=given, after=first["after"], sort="longest", status=409)
    row = first["items"][0]
    world.pg.execute(
        """UPDATE radio.call SET audio_seconds=999 WHERE event_id=(
        SELECT id FROM radio.event WHERE event_key=%s)""",
        (row["key"],),
    )
    ask(client, filter=given, after=first["after"], sort="shortest", status=410)
