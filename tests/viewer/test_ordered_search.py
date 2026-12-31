"""Search pages on an invented monthly catalogue with more copies than a page can hold."""

import asyncio

import pytest
from psycopg import AsyncConnection, AsyncCursor

from airsweeper.viewer.query import Filter, search
from tests.viewer.test_search_recording import _monthly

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
