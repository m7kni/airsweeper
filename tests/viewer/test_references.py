"""Invented offline mirrors through the CLI, viewer API and exported catalogue."""

import json

import pytest

from airsweeper import cli
from airsweeper.viewer.references import entries
from tests.viewer.test_edits import World, world

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]
ROOT = "/api/v1/catalogue"


def test_mirrors_are_independent_read_only_and_attributed(world: World) -> None:
    client = world.browser()

    def run(kind, data):
        path = world.folder / "input.json"
        path.write_text(json.dumps(data))
        return cli.main(["viewer", kind, str(path), "--config", str(world.config)])

    def imported():
        rows = client.get(ROOT + "?export=1").json()["entries"]
        return {row["name"]: row for row in rows if row.get("source")}

    tx = {
        "uuid": "example",
        "description": "Test beacon",
        "mode": "FM",
        "downlink_low": 100000,
        "private": "omit",
    }
    assert run("satnogs", [tx]) == cli.OK
    assert run("sondehub", {"test": {"station_name": "Test site", "position": [0, 0]}}) == cli.OK
    initial = imported()
    beacon = initial["Test beacon"]
    site = initial["Test site"]
    assert "CC BY-SA 4.0" in beacon["description"] and "SatNOGS" in beacon["source"]
    assert "CC BY-SA 2.0" in site["description"] and "SondeHub" in site["source"]
    assert site["measurements"]["Latitude"] == "0" and "omit" not in str(beacon)
    assert beacon["measurements"]["Downlink low"] == "100,000 Hz"
    endpoint = ROOT + "/" + site["id"]
    assert client.get(endpoint).json()["writable"] is False
    assert client.post(endpoint, json=site["personal"] | {"name": "Change"}).status_code == 403
    assert run("satnogs", [tx, tx]) != cli.OK
    assert imported() == initial
    assert run("satnogs", [tx | {"description": "Revised beacon"}]) == cli.OK
    current = imported()
    assert set(current) == {"Test site", "Revised beacon"}
    assert current["Revised beacon"]["id"] == beacon["id"] and current["Test site"] == site


@pytest.mark.parametrize("data", [[], [{"name": "Example", "position": [91, 0]}], {"test": None}])
def test_invalid_sites_are_not_a_snapshot(data):
    with pytest.raises(ValueError):
        entries("sondehub", data)
