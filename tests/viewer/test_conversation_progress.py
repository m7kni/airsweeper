"""Paging must make progress even when checking for a regroup is slow."""

from types import SimpleNamespace
from typing import Any

import pytest
from psycopg import AsyncCursor
from starlette.testclient import TestClient

from airsweeper.viewer.query import conversations, walk
from tests.viewer.test_calls import LIST, client, database, keys, pytestmark, world
from tests.viewer.test_edits import World
from tests.viewer.test_refresh import catch_up

__all__ = ["client", "database", "pytestmark", "world"]


def test_newest_continuation_progress_after_slow_regroup_check(
    world: World, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    catch_up(world)
    key = keys(world)
    budget = 10.0
    now = 0.0
    monkeypatch.setattr(walk, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(conversations, "Clock", lambda _: walk.Clock(budget, begun=now))

    asked = {"limit": 1, "sort": "newest"}
    reply = client.get(LIST, params=asked)
    assert reply.status_code == 200, reply.text
    first = reply.json()
    assert [card["key"] for card in first["items"]] == [key["ex-night-late.mp3"]]
    assert first["after"]

    execute = AsyncCursor.execute

    async def slow_group_scan(cursor: AsyncCursor, query: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal now
        result = await execute(cursor, query, *args, **kwargs)
        # Charge for an archive-wide scan of the membership, not for seeking the next calls.
        sql = str(query).lower()
        if "conversation_members" in sql and "group by conversation" in sql:
            now += 2 * budget
        return result

    monkeypatch.setattr(AsyncCursor, "execute", slow_group_scan)
    reply = client.get(LIST, params=asked | {"after": first["after"]})
    assert reply.status_code == 200, reply.text
    page = reply.json()
    assert page["after"] != first["after"], "newest conversation continuation stalled"
    assert [card["key"] for card in page["items"]] == [key["failed"]]
    assert page["marker"] == first["marker"]
