"""Count the viewer worker's queries on a quiet, populated search copy."""

import asyncio
import re
from collections import Counter
from typing import Any

import pytest
from psycopg import AsyncCursor

from airsweeper.viewer import jobs, refresh
from airsweeper.viewer.db import Database
from tests.viewer.test_alerts import post, preview
from tests.viewer.test_edits import World, world
from tests.viewer.test_refresh import on

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def test_idle_ticks(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    client = world.browser()
    draft = {"name": "Examples", "when": "word", "word": "example"}
    post(client, "/save", preview(client, draft, 0))
    world.load("first", ("Example one", 1))
    refresh.discover()
    monkeypatch.setattr(refresh, "_running", {})
    queries: Counter[str] = Counter()
    execute = AsyncCursor.execute

    async def count(cursor: AsyncCursor, query: Any, *args: Any, **kwargs: Any) -> Any:
        sql = query.decode() if isinstance(query, bytes) else str(query)
        if re.search(r"\bmd5\s*\(", sql, re.IGNORECASE):
            queries["hashes"] += 1
        if re.search(
            r"(insert into|update|delete from)\s+viewer_derived.refreshed\b", sql, re.IGNORECASE
        ):
            queries["writes"] += 1
        return await execute(cursor, query, *args, **kwargs)

    monkeypatch.setattr(AsyncCursor, "execute", count)

    async def tick(db: Database, second: int) -> None:
        for interval, work in jobs.TICKS:
            if work.__module__.startswith("airsweeper.viewer.refresh") and second % interval == 0:
                await work(db)
                await asyncio.gather(*refresh._running.values())

    async def run(db: Database) -> None:
        # Finish the initial load and let independent followers see each other's commits.
        for _ in range(3):
            await tick(db, 0)
        assert queries["hashes"] and queries["writes"]
        unread = "SELECT unread->>'count' FROM viewer.follow WHERE alert_on"
        assert world.pg.execute(unread).fetchone() == ("1",)
        queries.clear()
        for second in range(1, 121):
            await tick(db, second)
        assert dict(queries) == {}
        world.load("second", ("Example two", 2))
        await tick(db, 121)
        assert world.pg.execute(unread).fetchone() == ("2",)
        assert world.pg.execute("SELECT count(*) FROM viewer_derived.search_item").fetchone() == (
            2,
        )

        # A transaction already open at the previous check can commit after a newer one.
        with world.pg.transaction():
            world.pg.execute("UPDATE viewer_derived.loaded SET stamp=NULL WHERE step='search'")
            async with db.edit() as conn:
                await conn.execute("SELECT pg_current_xact_id()")
            await tick(db, 122)
        await tick(db, 123)
        assert world.pg.execute(
            "SELECT count(*) FROM viewer_derived.loaded WHERE step='search' AND stamp IS NOT NULL"
        ).fetchone() == (2,)

    on(world, run)
