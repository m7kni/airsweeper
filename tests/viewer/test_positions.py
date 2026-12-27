"""Check positions and the Search filter against the imported, invented reports."""

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, patch

from psycopg import AsyncConnection
from starlette.testclient import TestClient

from airsweeper.viewer import content
from airsweeper.viewer.query import Filter, match, walk
from tests.viewer.data import positions as made
from tests.viewer.test_edits import World, world
from tests.viewer.test_refresh import load

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def _get(client: TestClient, path: str, **params: Any) -> dict:
    reply = client.get(f"/api/v1/{path}", params=params)
    assert reply.status_code == 200, reply.text
    return reply.json()


def _pair(point: dict) -> dict[str, str]:
    return {k: point[k] for k in ("key", "recording")}


def test_position_filter_uses_item_visibility() -> None:
    # Compile the shared row condition at the database boundary, without requiring a server.
    conn = AsyncMock(spec=AsyncConnection)
    conn.execute.return_value.__aiter__.return_value = []  # there are no saved names
    compiled = asyncio.run(match.compile(conn, Filter(has=("position",))))
    assert content.ENCRYPTED in compiled.where, "position filter must use the shared item policy"


def test_sparse_positions_avoid_event_windows() -> None:
    # One window of unrelated traffic can consume the entire page budget. Check the
    # access path without needing a large database or depending on the machine speed.
    conn = AsyncMock(spec=AsyncConnection)
    conn.execute.return_value.__aiter__.return_value = []
    compiled = asyncio.run(match.compile(conn, Filter(has=("position",)), marker=1000))
    floor = datetime(2025, 1, 1, tzinfo=UTC)
    sources = asyncio.run(walk.tables(conn, compiled, floor, walk.FIRST))
    assert sources and not any(isinstance(source, walk.Items) for source in sources), (
        "positions must not walk windows of unrelated events"
    )


def test_sparse_first_page_and_backfill(world: World) -> None:
    old, recent, _ = made.recordings()
    load(world, old)
    busy = replace(recent, rows=[])
    for i in range(2000):
        busy.heard(made.MODE, i, decoded={"type": "status"})
    load(world, busy)
    client = world.browser()
    query = {"q": "has:position", "limit": 1}
    # Give the first page one successful database step, independent of elapsed time.
    limit = walk.Clock.limit

    @asynccontextmanager
    async def one_step(clock, conn):
        async with limit(clock, conn):
            yield
        clock.seconds = 0

    with patch.object(walk.Clock, "limit", one_step):
        first = _get(client, "positions", **query)
    assert first["points"], "the first step missed the old reports"
    [latest] = first["points"]
    assert latest["t"].startswith("2025-01-01T00:00:25")
    assert first["after"]
    assert _pair(latest) == _pair(_get(client, "search", **query)["items"][0])

    # Another recording of the same two points arrives after the first page.
    load(world, replace(old, name="map-late"))
    rest = _get(client, "positions", after=first["after"], **query)
    [earlier] = rest["points"]
    assert rest["complete"] and earlier["recording"] == latest["recording"]
    assert earlier["t"].startswith("2025-01-01T00:00:10")
    all_points = _get(client, "positions")["points"]
    assert len(all_points) == 4
    pages = []
    after = {}
    while len(pages) < 4:
        page = _get(client, "positions", **query, **after)
        [point] = page["points"]
        pages.append(_pair(point))
        if page["complete"]:
            break
        after = {"after": page["after"]}
    assert pages == [_pair(p) for p in all_points]
    assert len({p["recording"] for p in pages}) == 2
    scope = {
        "recordings": [latest["recording"]],
        "identities": [{"value": made.A}],
        "encrypted": False,
    }
    selected = _get(client, "positions", filter=json.dumps(scope))
    assert [_pair(p) for p in selected["points"]] == [_pair(latest), _pair(earlier)]
    scope["encrypted"] = True
    assert not _get(client, "positions", filter=json.dumps(scope))["points"]


def test_position_filter_and_trails(world: World) -> None:
    for rec in made.recordings():
        load(world, rec)
    excluded = made.mark_ineligible(world.pg)
    client = world.browser()
    filt = {"from": made.START, "to": made.END, "receivers": [made.RECEIVER]}
    query = {"filter": json.dumps(filt), "q": f"type:{made.MODE} has:position"}
    reply = _get(client, "positions", **query)
    points = reply["points"]
    assert reply["complete"] and reply["after"] is None
    items = _get(client, "search", **query)["items"]
    eligible = excluded.isdisjoint(p["key"] for p in [*points, *items])
    assert eligible, "position results include ineligible reports"
    assert [_pair(p) for p in points] == [_pair(i) for i in items]
    assert _get(client, "search/count", **query)["count"] == 7
    assert _get(client, "search/count", **query, routine="yes")["count"] == 0
    ambiguous, destination, b2, b1, a3, a2, a1 = points
    assert all(p["report"] == "Handset location" for p in points)
    for p in (ambiguous, destination):
        assert p["station"] is None and p["previous"] is None and not p["gap"]
    assert [p["station"]["id"] for p in (b1, b2, a1, a2, a3)] == [
        f"dmr-radio::{who}" for who in (made.B, made.B, made.A, made.A, made.A)
    ]
    assert b1["previous"] is None and b2["previous"] == _pair(b1)
    assert a1["previous"] is None and a2["previous"] == _pair(a1)
    assert a3["previous"] is None and a3["gap"]
    assert not any(p["gap"] for p in (a1, a2, b1, b2))
    assert reply["gap_seconds"] == 6 * 3600
    assert [a1[k] for k in ("altitude_m", "speed_kmh", "course_deg")] == [0, 0, 0]
    assert [a2[k] for k in ("altitude_m", "speed_kmh", "course_deg")] == [None, None, None]
    assert set(a3) == {
        "key",
        "recording",
        "t",
        "latitude",
        "longitude",
        "altitude_m",
        "speed_kmh",
        "course_deg",
        "station",
        "report",
        "previous",
        "gap",
    }
    _get(client, f"items/{a3['key']}", recording=a3["recording"])

    # The map-only route adds the same condition even without the explicit search filter.
    other = _get(client, "positions", filter=json.dumps(filt))["points"]
    [text] = [p for p in other if p["report"] == "Text with position"]
    assert "text" not in text and len(other) == len(points) + 1
    # A page boundary never manufactures a link to a point that is not on this page.
    first = _get(client, "positions", **query, limit=5)
    rest = _get(client, "positions", **query, after=first["after"], limit=5)
    assert [_pair(p) for p in first["points"] + rest["points"]] == [_pair(p) for p in points]
    assert rest["complete"] and not first["points"][-1]["gap"]
