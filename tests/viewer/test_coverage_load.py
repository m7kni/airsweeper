"""How much of a busy search copy does opening coverage read?"""

import asyncio
from contextlib import asynccontextmanager

from airsweeper.viewer import meaning
from tests.viewer import data
from tests.viewer.test_meaning import BASE, OPTIONS, browser, world
from tests.viewer.test_refresh import catch_up, load, remove
from tests.viewer.test_search import NOON

__all__ = ["browser", "world"]


def test_no_types_no_history():
    """With no permitted types even a large copy has a known empty estimate."""

    class Unread:
        def __getattr__(self, name):
            raise AssertionError("empty type selection still reads history")

    options = {**OPTIONS, "revision": 1, "spent": 0, "allowed": []}
    preview, parts = asyncio.run(meaning.plan(Unread(), options))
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
        message = next(r for r in report["rows"] if r["field"] == "Message")
        assert message["possible"] == message["ready"] == 1004
        assert gaps == {"possible": 1006, "ready": 1005}
        assert report["preview"]["words"] == 8 and not received
        assert len(work) == 2 and max(work) < 4000, f"coverage revisited the history: {work}"
    finally:
        remove(world, busy.name)
        catch_up(world)
