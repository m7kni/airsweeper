"""Follow invented calls through two independent viewer sessions."""

from __future__ import annotations

from datetime import datetime, timedelta

from tests.viewer.data import Recording, calls
from tests.viewer.test_calls import group, keys
from tests.viewer.test_edits import World, change, world
from tests.viewer.test_receptions import _choose, _read
from tests.viewer.test_refresh import catch_up, load

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]

PATH = "/api/v1/follows"
GROUP = {"identities": [{"id": f"dmr-group::{calls.GROUP}"}], "roles": ["group"]}


def follow(client, filters):
    response = client.post(PATH, json={"name": "Lamp", "filter": filters})
    assert response.status_code == 201, response.text
    return PATH + "/" + response.json()["id"]


def test_browsers_share_only_explicit_marks(world: World) -> None:
    load(world, calls.recordings()[0])
    catch_up(world)
    first, second = world.browser(), world.browser()
    change(first, "name", "Example speaker", subject="dmr-radio::EX-301")
    path = follow(first, GROUP)
    before = first.get(path).json()
    assert before["calls"] == 4 and before["marked"] is None
    assert [p["value"] for p in before["participants"]] == ["EX-301", "EX-302"]
    assert before["participants"][0]["name"] == "Example speaker"
    other = second.get(path).json()
    assert other["new"] == 4 and other["late"] == 0
    assert other["last"].startswith("2025-07-10T17:00:07")
    # An old recording arrives between opening the page and pressing the button.
    late = Recording("behind", "EX-Receiver-3", calls.SIX - timedelta(hours=1), calls.CHANNEL)
    late.add("calls", "dmr", **calls.lamp(10, "behind", source="EX-303"))
    load(world, late)
    assert first.post(path + "/seen", json={"marker": before["marker"]}).status_code == 200
    assert second.post(path + "/seen", json={"marker": other["marker"]}).status_code == 409
    later = second.get(path).json()
    assert later["new"] == later["calls"] == later["total_participants"] == 0
    assert later["late"] == 1 and later["items"][0]["late"]
    assert later["queue"][0]["key"] == keys(world)["ex-lamp-behind.mp3"]
    assert second.post(path + "/seen", json={"marker": later["marker"]}).status_code == 200
    marked = first.get(path).json()
    assert marked["late"] == 0
    start = datetime.fromisoformat(marked["marked"]) + timedelta(microseconds=1)
    fresh = Recording("fresh", "EX-Receiver-4", start, calls.CHANNEL)
    fresh.add("calls", "dmr", **calls.lamp(0, "fresh", source="EX-304"))
    load(world, fresh)
    catch_up(world)
    now = first.get(path).json()
    assert now["calls"] == 1 and now["late"] == 0
    assert [p["value"] for p in now["participants"]] == ["EX-304"]
    assert len(now["week"]) == 7 and sum(d["count"] for d in now["week"]) == 1
    assert second.delete(path).status_code == 200
    assert first.get(PATH).json()["follows"] == []


def test_queue_uses_preferred_reception_and_separation(world: World) -> None:
    for recording in calls.recordings():
        load(world, recording)
    catch_up(world)
    client = world.browser()
    path = follow(client, {"identities": [{"id": "dmr-radio::EX-302"}]})
    assert client.get(path).json()["calls"] == 2
    group(world)
    report = client.get(path).json()
    assert report["calls"] == 2
    item = report["items"][1]
    copies = _read(client, {"key": item["key"], "recording": item["rec"]})["items"]
    other = next(one for one in copies if one["key"] != item["key"])
    _choose(client, copies, {"key": other["key"], "recording": other["recording"]})
    # The other transmission was heard but has no stored sound.
    assert client.get(path).json()["queue"] == [{"key": other["key"], "rec": other["recording"]}]
    _choose(client, copies, "separate")
    assert client.get(path).json()["calls"] == 3


def test_new_tag_after_opening_cannot_be_silently_marked(world: World) -> None:
    load(world, calls.recordings()[0])
    catch_up(world)
    client = world.browser()
    path = follow(client, {"tags": ["Lamp"]})
    empty = client.get(path).json()
    assert empty["calls"] == 0
    change(client, "tag", True, keys(world)["ex-lamp-one.mp3"], tag="Lamp")
    assert client.post(path + "/seen", json={"marker": empty["marker"]}).status_code == 409
    current = client.get(path).json()
    assert current["calls"] == 1 and current["marked"] is None


def test_silent_calls_do_not_fill_the_queue(world: World) -> None:
    recording = calls.long(101)
    for _, row in recording.rows[1:]:
        row["file"] = ""
    load(world, recording)
    catch_up(world)
    client = world.browser()
    path = follow(client, {"frequencies": [{"hz": calls.CHANNEL + 150_000}]})
    report = client.get(path).json()
    assert report["calls"] == report["unseen_calls"] == 101
    key = keys(world)["ex-long-0.mp3"]
    assert [one["key"] for one in report["queue"]] == [key], (
        "silent calls displaced the stored call"
    )
    assert report["audible_calls"] == 1
    # Stored sound is not enough when a later decoder marks the body protected.
    world.pg.execute(
        """UPDATE radio.event SET fields='{"decoded":{"protected":true}}' WHERE event_key=%s""",
        (key,),
    )
    protected = client.get(path).json()
    assert protected["queue"] == [] and protected["calls"] == 101
    assert protected["audible_calls"] == 0
    assert client.post(path + "/seen", json={"marker": protected["marker"]}).status_code == 200
    assert client.get(path).json()["unseen_calls"] == 0


def test_channel_keeps_lists_bounded(world: World) -> None:
    load(world, calls.long(150))
    catch_up(world)
    client = world.browser()
    path = follow(client, {"frequencies": [{"hz": calls.CHANNEL + 150_000}]})
    report = client.get(path).json()
    assert report["calls"] == report["unseen_calls"] == report["audible_calls"] == 150
    assert len(report["items"]) == 20 and len(report["queue"]) == 100
    assert report["queue"][0]["key"] == keys(world)["ex-long-149.mp3"]
