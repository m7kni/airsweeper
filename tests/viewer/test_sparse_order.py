"""Bound work on the first two ordered pages of a mixed monthly catalogue."""

import asyncio

import pytest
from psycopg import AsyncConnection

from airsweeper.viewer.query import Filter, search
from airsweeper.viewer.refresh import search_items
from tests.viewer.test_ordered_search import catalogue
from tests.viewer.test_search_recording import _frame_counts

pytest_plugins = ["tests.test_listen_search"]


def _recording_joins(node):
    children = node.get("Plans", [])
    if node.get("Join Type") and any(
        child.get("Relation Name") == "recording"
        or any(one.get("Relation Name") == "recording" for one in child.get("Plans", []))
        for child in children
    ):
        yield node["Actual Rows"] * node["Actual Loops"]
    for child in children:
        yield from _recording_joins(child)


def test_order_work(postgres, monkeypatch: pytest.MonkeyPatch) -> None:
    pg, dsn = postgres
    catalogue(pg)
    # Only the longest calls have speech. Their copies often win a filtered search.
    pg.execute(
        """UPDATE hot_event SET t=t+sample_start*interval '1 second' WHERE kind='message';
        INSERT INTO document(event_id,part,t,freq_hz,protocol_id,text,text_hash)
        SELECT id,'transcript',t,freq_hz,protocol_id,'lantern',md5('lantern')::uuid
        FROM event WHERE kind='call' AND sample_start>=40000 AND sample_start%9=8;
        ANALYZE hot_event; ANALYZE document;""",
        prepare=False,
    )
    execute = AsyncConnection.execute
    work, joins = [], []

    async def measure(conn, query, *args, **kwargs):
        if isinstance(query, bytes) and b"ORDER BY" in query:
            plan = await execute(
                conn, b"EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) " + query, *args, **kwargs
            )
            row = await plan.fetchone()
            assert row is not None
            node = row[0][0]["Plan"]
            work.extend(_frame_counts(node, ("hot_event", "frame_")))
            joins.extend(_recording_joins(node))
        return await execute(conn, query, *args, **kwargs)

    async def read():
        excessive = []
        async with await AsyncConnection.connect(dsn.read_text()) as conn:
            await conn.execute("SET search_path=radio,public")
            recording = pg.execute("SELECT uid FROM recording WHERE id=1").fetchone()[0]
            await search_items._recording(conn, recording)
            monkeypatch.setattr(AsyncConnection, "execute", measure)
            for sort, extra in [
                ("oldest", {}),
                ("longest", {}),
                ("shortest", {}),
                ("shortest", {"has": ["transcript"]}),
                ("shortest", {"words": [{"text": "lantern"}]}),
            ]:
                given = Filter.read({"call_visibility": "visible", **extra} if extra else {})
                where = "e.kind<>'frame' AND (e.kind<>'call' OR e.sample_start%2=0)"
                if extra:
                    where = "e.kind='call' AND e.sample_start>=40000 AND e.sample_start%9=8 AND e.sample_start%10>=2"
                order = {
                    "oldest": "e.t,e.uid",
                    "shortest": "c.audio_seconds,e.t DESC,e.uid DESC",
                    "longest": "c.audio_seconds DESC NULLS LAST,e.t DESC,e.uid DESC",
                }[sort]
                expected = pg.execute(
                    f"SELECT e.event_key FROM event e LEFT JOIN call c ON c.event_id=e.id WHERE {where} ORDER BY {order} LIMIT 20".encode()
                ).fetchall()
                after = None
                for index in (0, 10):
                    work.clear()
                    joins.clear()
                    page = await search.page(conn, given, after, limit=10, sort=sort, seconds=5)
                    after = page["after"]
                    assert after and [item["key"] for item in page["items"]] == [
                        key for (key,) in expected[index : index + 10]
                    ]
                    # A length scan has no measurement index, but it need not join
                    # every event to a recording. Sparse and time searches can seek.
                    if extra:
                        slow = sum(work) > 30000
                    elif sort == "oldest":
                        slow = sum(work) > 3000
                    else:
                        slow = max(joins, default=0) > 3000
                    if slow:
                        excessive.append((sort, extra, index, sum(work), max(joins, default=0)))
        assert not excessive, f"ordered page read unrelated rows: {excessive}"

    asyncio.run(read())


def test_recording_tie(postgres) -> None:
    """One repeated event key spans a whole candidate batch and several pages."""
    pg, dsn = postgres
    catalogue(pg)
    pg.execute(
        """INSERT INTO recording(uid,path,start)
        SELECT md5('extra '||i)::uuid,'/invented/extra/'||i,'2025-01-01Z'
        FROM generate_series(1,10) i;
        INSERT INTO event(t,sample_start,freq_hz,uid,event_key_bytes,recording_id,
            bandwidth_hz,protocol_id,decoder_id,kind,checked,encrypted,seconds)
        SELECT '2024-12-31Z',0,401000000,left(k,32)::uuid,decode(k,'hex'),id,
            12500,1,1,'message','passed',false,50
        FROM recording CROSS JOIN (SELECT md5('repeated')||md5('key') AS k) fixture;""",
        prepare=False,
    )
    expected = [uid.hex for (uid,) in pg.execute("SELECT uid FROM recording ORDER BY uid")]

    async def read():
        async with await AsyncConnection.connect(dsn.read_text()) as conn:
            await conn.execute("SET search_path=radio,public")
            for sort, wanted in [("oldest", expected), ("longest", expected[::-1])]:
                after = None
                seen = []
                for _ in range(3):
                    page = await search.page(conn, Filter(), after, limit=40, sort=sort)
                    seen.extend(item["recording"] for item in page["items"])
                    after = page["after"]
                    assert after
                assert seen[: len(wanted)] == wanted

    asyncio.run(read())
