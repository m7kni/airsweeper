"""What can run here, permitted reference suggestions and imports still waiting."""

import pytest

from airsweeper import reference
from tests.test_reference import small
from tests.viewer.test_edits import World, world
from tests.viewer.test_recordings import Night

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["small", "world"]


def test_viewer_reference(
    world: World, small: reference.Register, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = world.browser()
    types = client.get("/api/v1/detectors").json()["types"]
    carrier = next(row for row in types if row["id"] == "carrier")
    assert carrier["label"] == "Bare carrier" and "carrier" in carrier["detectors"]
    assert carrier["available"] and not carrier["missing"]
    assert carrier["tested"] and 0 < carrier["false_limit"] < 1

    monkeypatch.setattr(
        reference, "_snapshot", lambda tables: small if tables.manifest.id == "uk" else None
    )
    url = "/api/v1/register"
    reply = client.get(url, params={"hz": 453_001_000, "type": "nfm-voice"})
    assert reply.json()["dated"] == small.dated
    assert reply.json()["attribution"] == (
        "Contains information from the Ofcom Wireless Telegraphy Register, © Ofcom, "
        "licensed under the Open Government Licence v3.0."
    )
    users = reply.json()["possible_users"]
    assert users[0]["name"] == "Example Taxis Ltd" and users[0]["fits"]
    assert users[1]["name"] == "Example Council" and not users[1]["fits"]
    assert all(row["km"] is None for row in users)
    assert client.get(url, params={"hz": 453_012_500}).json()["possible_users"] == []
    assert client.get(url + "?hz=1&hz=2").status_code == 400
    assert client.get(url + "?hz=-1").status_code == 400


def test_harvest_counts_include_only_finished_results(world: World) -> None:
    night = Night(world)
    night.job(1)
    night.job(2, loaded=None)
    night.job(3, loaded=None, load_error="OSError")
    night.job(4, "running")
    night.job(5, "ready")
    night.job(6, "error", error="ValueError")
    url = "/api/v1/harvest"
    assert night.client.get(url).json() == {"published": 1, "waiting": 2}
    world.pg.execute("REVOKE SELECT ON radio.harvest_job FROM example_read")
    assert night.client.get(url).json() == {"published": None, "waiting": None}
