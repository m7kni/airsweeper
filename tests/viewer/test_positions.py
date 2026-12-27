"""Check positions and the Search filter against the imported, invented reports."""

import json
from typing import Any

from starlette.testclient import TestClient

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


def test_position_filter_and_trails(world: World) -> None:
    for rec in made.recordings():
        load(world, rec)
    client = world.browser()
    filt = {"from": made.START, "to": made.END, "receivers": [made.RECEIVER]}
    query = {"filter": json.dumps(filt), "q": f"type:{made.MODE} has:position"}
    reply = _get(client, "positions", **query)
    points = reply["points"]
    assert reply["complete"] and reply["after"] is None
    assert [_pair(p) for p in points] == [
        _pair(i) for i in _get(client, "search", **query)["items"]
    ]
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
