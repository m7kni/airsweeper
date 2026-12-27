"""How much of a busy search copy does opening coverage read?"""

import asyncio
from contextlib import asynccontextmanager
from typing import Any

from airsweeper.viewer import meaning
from airsweeper.viewer.refresh import coverage, search_items
from tests.viewer import data
from tests.viewer.test_edits import change
from tests.viewer.test_meaning import BASE, OPTIONS, browser, world
from tests.viewer.test_refresh import catch_up, frames_for_many, load, on, remove
from tests.viewer.test_search import NOON, transcribe

__all__ = ["browser", "world"]


def test_no_types_no_history():
    """With no permitted types even a large copy has a known empty estimate."""

    class Unread:
        def __getattr__(self, name):
            raise AssertionError("empty type selection still reads history")

    options = {**OPTIONS, "revision": 1, "spent": 0, "allowed": []}
    connection: Any = Unread()
    preview, parts = asyncio.run(meaning.plan(connection, options))
    assert not parts and not preview["rows"] and preview["words"] == preview["count"] == 0


def test_coverage_reads_less_than_one_pass(world, browser, monkeypatch):
    client, received = browser
    busy = data.Recording("busy", "EX-Receiver-2", NOON, data.PAGER)
    for i in range(4000):
        decoded = {"text": "Please bring the ladder"} if i % 4 == 0 else {"type": "state"}
        busy.heard("pocsag", 100 + i / 2, decoded=decoded)
    load(world, busy)
    try:
        catch_up(world)
        assert client.post(BASE + "meaning/settings", json=OPTIONS).is_success
        db = client.app.app.state.db
        read = db.read
        work = []

        @asynccontextmanager
        async def measure(*args, **kwargs):
            async with read(*args, **kwargs) as conn:
                yield conn
                row = await (
                    await conn.execute("""SELECT seq_tup_read+idx_tup_fetch
                    FROM pg_stat_xact_user_tables WHERE schemaname='radio' AND relname='event'""")
                ).fetchone()
                work.append(row[0])

        monkeypatch.setattr(db, "read", measure)
        report = client.get(BASE + "coverage").json()
        gaps = client.get(BASE + "coverage/gaps").json()
        assert "rows" in report, report
        message = next(r for r in report["rows"] if r["field"] == "Message")
        assert message["possible"] == message["ready"] == 1004
        assert gaps == {"possible": 1006, "ready": 1005}
        assert report["preview"]["words"] == 8 and not received
        assert len(work) == 2 and max(work) < 4000, f"coverage revisited the history: {work}"
        print(f"Event reads at the end of coverage and gaps: {work}")
        assert report["preview"]["rows"][0]["waiting"] == 1001
        edge = client.get(
            BASE + "coverage/gaps",
            params={"from": "2025-10-27T12:01:40Z", "to": "2025-10-27T12:01:42Z"},
        )
        assert edge.json() == {"possible": 1, "ready": 1}
        quote = {"quote": report["preview"]["quote"]}
        world.pg.execute("UPDATE radio.event SET encrypted=true WHERE t>='2025-10-27T12:01:40Z'")
        assert client.post(BASE + "meaning/index", json=quote).status_code == 409
        assert not received
        load(world, busy, version="2")
        assert client.get(BASE + "coverage").json()["loading"]
        assert client.get(BASE + "coverage/gaps").json() == {"loading": True}
        assert client.post(BASE + "meaning/index", json=quote).status_code == 409
        catch_up(world)
        assert client.post(BASE + "meaning/index", json=quote).json() == {"indexed": 2}
        assert received == ["Please bring the ladder", "Please move the vehicle"]
        current = client.get(BASE + "coverage").json()["preview"]
        assert current["words"] == 0 and current["rows"][0]["ready"] == 1001
    finally:
        remove(world, busy.name)
        catch_up(world)


def test_large_quote_and_listener_totals(world, browser):
    client, received = browser
    report = lambda: client.get(BASE + "coverage").json()
    busy = data.Recording("passages", "EX-Receiver-2", NOON, data.PAGER)
    for i in range(1200):
        word = chr(97 + i // 26 // 26) + chr(97 + i // 26 % 26) + chr(97 + i % 26)
        busy.heard("flex", 100 + i, decoded={"text": f"Please bring the {word}"})
    load(world, busy)
    pg = world.pg
    model = pg.execute(
        "INSERT INTO radio.embedding_model(name,dimensions) VALUES('invented',2) RETURNING id"
    ).fetchone()[0]
    try:
        pg.execute(
            "INSERT INTO radio.embedding SELECT md5(n::text)::uuid,%s,'[0,1]'::halfvec FROM generate_series(1,1100) n",
            (model,),
        )
        catch_up(world)
        settings = OPTIONS | {"daily": 404, "allowed": ["flex"]}
        assert client.post(BASE + "meaning/settings", json=settings).is_success
        first = report()
        assert first["replica"]["models"] == [{"name": "invented", "texts": 1100, "dimensions": 2}]
        assert first["preview"]["words"] == 400 and first["preview"]["rows"][0]["possible"] == 1201
        assert client.post(
            BASE + "meaning/index", json={"quote": first["preview"]["quote"]}
        ).json() == {"indexed": 100}
        assert received[0] == "Please bring the bud" and len(set(received)) == 100
        pg.execute(
            "DELETE FROM radio.embedding WHERE model=%s AND text_hash=md5('1')::uuid", (model,)
        )
        on(world, coverage._compare)
        second = report()
        assert second["replica"]["models"][0]["texts"] == 1099
        assert second["preview"]["words"] == 4 and second["preview"]["rows"][0]["ready"] == 100
    finally:
        pg.execute("DELETE FROM radio.embedding WHERE model=%s", (model,))
        pg.execute("DELETE FROM radio.embedding_model WHERE id=%s", (model,))
        remove(world, busy.name)
        catch_up(world)


def test_summaries_follow_edits_and_independent_readings(world, browser):
    client, _ = browser
    report = lambda: client.get(BASE + "coverage").json()
    many = frames_for_many()
    for i in range(1200):
        many.heard("example", 100 + i, decoded={"type": "state"})
    load(world, many)
    try:
        catch_up(world)
        key, uid = world.pg.execute(
            "SELECT event_key,r.uid FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id WHERE e.kind='frame' ORDER BY e.t LIMIT 1"
        ).fetchone()
        change(client, "note", "a note", items=[{"key": key, "recording": uid.hex}])
        change(client, "name", "First", subject="dmr-radio::EX-1")
        change(client, "name", "Second", subject="dmr-group::EX-TG1")
        rows = {r["field"]: r for r in report()["rows"] if r["day"] == "2025-10-26"}
        assert rows["Name"]["ready"] == 6 and rows["Note"]["ready"] == 1
        assert rows["Identity"]["waiting"] == 1
        call = world.pg.execute("SELECT event_key FROM radio.event WHERE kind='call'").fetchone()[0]
        transcribe(world, call, "late", "Please open the door")
        on(world, coverage._compare)
        assert report()["loading"]
        catch_up(world)
        late = lambda: next(row for row in report()["rows"] if row["model"] == "late")
        assert late()["waiting"] == 1
        on(world, search_items.transcripts)
        on(world, coverage._compare)
        catch_up(world)
        assert late()["ready"] == 1
    finally:
        world.pg.execute("DELETE FROM radio.transcript WHERE model='late'")
        remove(world, many.name)
        on(world, search_items.transcripts)
        on(world, coverage._compare)
        catch_up(world)
