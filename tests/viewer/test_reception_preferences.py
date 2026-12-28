"""Saved reception choices through the viewer, with invented calls and no audio."""

from __future__ import annotations

from typing import Any

from starlette.testclient import TestClient

from airsweeper.viewer.edits import items
from tests.viewer.data import Recording, calls
from tests.viewer.test_calls import ask, group, keys
from tests.viewer.test_edits import World, world
from tests.viewer.test_refresh import catch_up, load, remove

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def _load(
    world: World, name: str, snr: int, second: float = 10, *, version: str = "1"
) -> dict[str, str]:
    made = Recording(name, f"EX-{name}", calls.SIX, calls.CHANNEL)
    made.add("calls", "dmr", **calls.lamp(second, name, source="EX-301", snr_db=snr))
    load(world, made, version)
    return {"key": keys(world)[f"ex-lamp-{name}.mp3"], "recording": made.source["uid"][:32]}


def _url(item: dict[str, str]) -> str:
    return f"/api/v1/items/{item['key']}/receptions?recording={item['recording']}"


def _get(client: TestClient, item: dict[str, str]) -> dict[str, Any]:
    reply = client.get(_url(item))
    assert reply.status_code == 200, reply.text
    return reply.json()


def _ref(row: dict[str, Any]) -> dict[str, str]:
    return {"key": row["key"], "recording": row["recording"]}


def _save(
    client: TestClient,
    item: dict[str, str],
    group_items: list[dict[str, Any]],
    choice: dict[str, str] | str,
    status: int = 200,
) -> None:
    reply = client.post(
        _url(item), json={"items": [_ref(x) for x in group_items], "choice": choice}
    )
    assert reply.status_code == status, reply.text
    if status == 409:
        assert reply.json()["error"]["code"] == "changed_copies"


def _preferred(found: dict[str, Any]) -> list[dict[str, str]]:
    return [_ref(row) for row in found["items"] if row["preferred"]]


def test_preference_survives_a_third_recording_and_can_be_reset(world: World) -> None:
    first = _load(world, "first", 20)
    chosen = _load(world, "chosen", 5, 10.02)
    group(world)
    catch_up(world)
    client = world.browser()
    pair = _get(client, first)["items"]
    _save(client, first, pair, chosen)
    assert _preferred(_get(client, first)) == [chosen]

    third = _load(world, "third", 30, 10.04)
    group(world)
    catch_up(world)
    found = _get(client, third)
    assert sorted(row["recording"] for row in found["items"]) == sorted(
        item["recording"] for item in (first, chosen, third)
    )
    assert found["decided"], "the saved preference was lost when a third recording joined"
    assert _preferred(found) == [chosen]
    line = ask(client, first["key"])
    assert {row["key"]: row["copy_of"] for row in line["calls"]} == {
        first["key"]: chosen["key"],
        chosen["key"]: None,
        third["key"]: chosen["key"],
    }
    _save(client, first, pair, "reset", 409)
    _save(client, third, found["items"], "reset")
    cleared = _get(client, first)
    assert not cleared["decided"] and _preferred(cleared) == [third]


def test_preference_follows_a_reloaded_recording(world: World) -> None:
    first = _load(world, "first", 20)
    chosen = _load(world, "chosen", 5, 10.02)
    catch_up(world)
    client = world.browser()
    _save(client, first, _get(client, first)["items"], chosen)

    moved = _load(world, "chosen", 5, 10.06, version="2")
    assert moved["key"] != chosen["key"]
    world.run(items.relink)
    catch_up(world)
    found = _get(client, first)
    assert found["decided"], "the saved preference was lost after the recording reloaded"
    assert _preferred(found) == [moved]


def test_two_saved_pairs_do_not_decide_a_larger_group(world: World) -> None:
    first = _load(world, "first", 20)
    second = _load(world, "second", 5, 10.02)
    catch_up(world)
    client = world.browser()
    _save(client, first, _get(client, first)["items"], second)
    remove(world, "second")
    third = _load(world, "third", 30, 10.04)
    catch_up(world)
    _save(client, first, _get(client, first)["items"], first)

    assert _load(world, "second", 5, 10.02) == second
    catch_up(world)
    found = _get(client, first)
    assert found["recordings"] == 3
    assert not found["decided"] and _preferred(found) == [third]
    _save(client, first, found["items"], second)
    assert _preferred(_get(client, first)) == [second]
