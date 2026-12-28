"""Walk viewer lists as an app would. Only after decides whether to ask again."""

from collections.abc import Iterator
from typing import Any

import pytest
from starlette.testclient import TestClient

from airsweeper.viewer import paging
from airsweeper.viewer.api import sweep
from tests.viewer.data import calls, positions, trunked
from tests.viewer.data import sweep as survey
from tests.viewer.test_calls import group
from tests.viewer.test_edits import World, change, nine, world
from tests.viewer.test_recordings import Night
from tests.viewer.test_refresh import catch_up, load
from tests.viewer.test_unknown import family

__all__ = ["world"]
pytest_plugins = ["tests.test_listen_search"]


def pages(client: TestClient, path: str, **query: Any) -> Iterator[dict]:
    for _ in range(100):
        response = client.get("/api/v1/" + path, params=query)
        assert response.status_code == 200, response.text
        page = response.json()
        yield page
        if page["after"] is None:
            return
        query["after"] = page["after"]
    pytest.fail(f"{path} did not end")


def test_list_continuations(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    night = Night(world)
    night.record("first", 0, texts=2)
    night.record("second", 15, texts=2)
    client = night.client

    def walk(path: str, field: str, key: str, **query: Any) -> None:
        complete = client.get("/api/v1/" + path, params=query).json()
        assert complete["after"] is None
        expected = [item[key] for item in complete[field]]
        assert len(set(expected)) > 1, path
        assert [
            item[key] for page in pages(client, path, limit=1, **query) for item in page[field]
        ] == expected

    walk("recordings", "recordings", "recording")
    walk("recordings/jobs", "jobs", "job")
    keys = nine(world)
    for key in keys[:2]:
        change(client, "note", "Example", key, was=None)
    walk("changes", "changes", "id")
    walk("messages", "items", "key")
    walk("search", "items", "key")
    load(world, positions.recordings()[0])
    walk("positions", "points", "key")
    for recording in calls.recordings():
        load(world, recording)
    group(world)
    load(world, family(size=51))
    catch_up(world)
    walk("calls/conversations", "items", "key")
    readings = list(pages(client, "unknown"))
    assert len(readings) == 2
    assert len({item["key"] for page in readings for item in page["items"]}) == 51
    frames = trunked.recording("frames")
    for i in range(3):
        frames.heard("dmr", i, decoded={"type": "example", "opcode": 3, **trunked.GROUP_FIELDS})
    load(world, frames)
    walk("trunked/items", "items", "key", frame="example")
    monkeypatch.setattr(paging, "COUNTED", 2)
    # An opcode filter walks the source rows rather than the hourly rankings.
    sections = pages(client, "trunked/summary", view="frames", frame="example", opcode=3)
    assert [section["events"] for section in sections] == [2, 1]


def test_devices_and_empty_packet_page(world: World) -> None:
    reports = trunked.recording("reports")
    for i in range(61):
        device = {"scheme": "rtl433/example", "value": f"EX-{i}", "role": "device"}
        reports.heard("sensor-rtl433", i, parties=[device])
    # Only the newest and oldest packets match. A whole intermediate scan is empty.
    for i in range(662):
        variant = "wanted" if i in (0, 661) else "other"
        reports.heard("ax25", 100 + i, decoded={"type": "UI", "variant": variant})
    load(world, reports)
    client = world.browser()
    devices = list(pages(client, "devices"))
    assert len(devices) == 2
    assert [r["device"]["value"] for p in devices for r in p["devices"]] == [
        f"EX-{i}" for i in reversed(range(61))
    ]
    packets = list(pages(client, "packets", type="ax25", variant="wanted"))
    assert packets[1]["items"] == [] and packets[1]["after"]
    newest, oldest = [row for p in packets for row in p["items"]]
    assert newest["t"] > oldest["t"] and newest["variant"] == oldest["variant"] == "wanted"
    assert all(p["next"] == p["after"] for p in devices + packets)
    legacy = client.get("/api/v1/devices", params={"after": devices[0]["next"]})
    assert legacy.json()["devices"] == devices[1]["devices"]
    query = {"after": packets[-2]["next"], "type": "ax25", "variant": "wanted"}
    assert client.get("/api/v1/packets", params=query).json()["items"] == [oldest]


def test_sweep_continuations(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    survey.fill(world.pg)
    world.pg.execute(
        "INSERT INTO viewer_derived.sweep_pair VALUES (%s,154000000,'EX-A','EX-B',1,4)",
        (survey.SNAPSHOT,),
    )
    client = world.browser()
    monkeypatch.setattr(sweep, "_PAGE", 1)
    for suffix, field, key in (
        ("signals", "signals", "key"),
        (f"signals/{survey.PAGER}", "visits", "at"),
        ("plan", "plan", "centre_hz"),
        ("compare", "comparison", "centre_hz"),
    ):
        path = f"sweep/{survey.SNAPSHOT}/{suffix}"
        first, last = pages(client, path)
        assert first["next"] == first["after"] == 1
        assert last["next"] is last["after"] is None
        assert first[field][0][key] != last[field][0][key]
        legacy = client.get("/api/v1/" + path, params={"offset": first["next"]}).json()
        assert legacy == last
