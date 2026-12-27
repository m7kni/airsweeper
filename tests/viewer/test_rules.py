"""Automatic tags on invented old and new recordings, through the HTTP API and refresh."""

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

from starlette.testclient import TestClient

from airsweeper.viewer import rules
from tests.viewer.test_edit_api import pair
from tests.viewer.test_edits import World, change, world
from tests.viewer.test_refresh import catch_up

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]

ROOT = "/api/v1/rules"
DRAFT = {
    "name": "Weather",
    "tag": "Review",
    "enabled": True,
    "search": {"q": "rain", "filter": {"kinds": ["message"]}},
}


def post(client: TestClient, path: str, draft: dict, status: int = 200) -> dict:
    reply = client.post(ROOT + path, json=draft)
    assert reply.status_code == status, reply.text
    return reply.json()


def save(client: TestClient, draft: dict) -> dict:
    checked = post(client, "/preview", draft)
    return post(client, "/save", draft | {"id": checked["rule"]["id"], "token": checked["token"]})


def test_preview_groups_restored_slots_across_cursor_batches() -> None:
    # One public item with two earlier tag assignments. A fetch can end between them.
    event = ("a" * 64, UUID(int=1), "message", datetime(2025, 1, 1, tzinfo=UTC), 100000, True)
    rows = [
        (*event, str(UUID(int=n)), {"name": "One", "version": n}, False, False, False)
        for n in (1, 3)
    ]
    conn = MagicMock(execute=AsyncMock())
    cursor = conn.cursor.return_value.__aenter__.return_value
    cursor.execute = AsyncMock()
    cursor.fetchmany = AsyncMock(side_effect=[[rows[0]], [rows[1]], []])
    draft = {
        "id": str(UUID(int=7)),
        "name": "One",
        "version": 4,
        "tag": "Four",
        "enabled": True,
        "filter": {"kinds": ["message"]},
    }
    parts = asyncio.run(rules.evaluate(conn, draft, None))["lists"]
    assert parts["add"]["count"] == 1
    assert parts["remove"]["count"] == 1
    assert [item["key"] for item in parts["add"]["items"]] == [event[0]]


def test_load_resolves_tag_dependencies(world: World) -> None:
    client = world.browser()
    weather = save(client, DRAFT | {"tag": "Weather"})["rule"]
    save(client, DRAFT | {"name": "Archive", "tag": "Filed", "search": {"q": "tag:weather"}})
    save(client, DRAFT | {"name": "All", "tag": "Both", "search": {"q": "tag:Filed tag:Weather"}})
    save(client, DRAFT | {"name": "Cycle", "tag": "Weather", "search": {"q": "tag:Filed"}})
    save(client, DRAFT | {"name": "Self", "tag": "Alone", "search": {"q": "tag:Alone"}})
    world.load("first", ("rain", 1), ("clear", 2))
    catch_up(world)
    assert world.tagged("Filed") == ["rain"]
    assert world.tagged("Both") == ["rain"]
    assert world.tagged("Weather") == ["rain", "rain"]
    assert not world.tagged("Alone")
    path = "/api/v1/changes"
    first = client.get(path).json()
    assert sorted(one["edit"]["name"] for one in first["changes"][:4]) == [
        "All",
        "Archive",
        "Cycle",
        "Weather",
    ]
    world.load("first", ("rain", 1), ("clear", 2), version="same")
    catch_up(world)
    assert client.get(path).json() == first
    save(
        client,
        DRAFT | {"id": weather["id"], "version": 1, "tag": "Weather", "search": {"q": "snow"}},
    )
    world.load("first", ("rain", 1), ("snow", 2), version="2")
    catch_up(world)
    assert world.tagged("Both") == ["snow"]
    assert world.tagged("Filed") == ["snow"]
    assert world.tagged("Weather") == ["snow", "snow"]
    post(client, "/preview", DRAFT | {"search": {"q": "-tag:Weather"}}, 400)


def test_partial_undo_with_multiple_owned_tags(world: World) -> None:
    old = world.load("old", *((f"rain {n}", n) for n in range(45)))
    catch_up(world)
    client = world.browser()
    source = save(client, DRAFT | {"tag": "First"})["rule"]["id"]
    draft = DRAFT | {"id": source}
    second = save(client, draft | {"tag": "Second", "version": 1})
    save(client, draft | {"tag": "Third", "version": 2})
    path = f"/api/v1/changes/{second['change']}/undo"
    undo = client.post(path, json={})
    assert undo.status_code == 200 and undo.json()["counts"]["held"] > 0
    assert world.tagged("First") == world.tagged("Third") == sorted(old)
    change(client, "tag", True, old["rain 0"], tag="First")
    current = draft | {"tag": "Third", "version": 3}
    parts = post(client, "/preview", current)["lists"]
    assert [parts[name]["count"] for name in ("add", "already", "remove")] == [0, 45, 45]
    fourth = draft | {"tag": "Fourth", "version": 3}
    preview = post(client, "/preview", fourth)
    for group in ("add", "remove"):
        part = preview["lists"][group]
        assert part["count"] == 45
        edge = part["items"][-1]
        rest = post(
            client,
            "/preview",
            fourth | {"token": preview["token"], "after": edge["key"] + edge["recording"]},
        )
        assert [item["key"] for item in part["items"] + rest["lists"][group]["items"]] == [
            old[f"rain {n}"] for n in reversed(range(45))
        ]
    saved = save(client, fourth)
    assert world.tagged("First") == ["rain 0"]
    assert not world.tagged("Third")
    assert world.tagged("Fourth") == sorted(old)
    where = pair(world, old["rain 0"])
    item = client.get(
        f"/api/v1/edits/items/{where['key']}", params={"recording": where["recording"]}
    )
    tags = {tag["name"]: tag for tag in item.json()["tags"]}
    assert tags["First"]["manual"] and not tags["First"]["automatic"]
    assert tags["Fourth"]["rules"] == [{"id": source, "name": "Weather", "version": 4}]
    assert save(client, fourth | {"version": 4})["change"] is None
    change_path = f"/api/v1/changes/{saved['change']}"
    assert client.get(change_path).json()["counts"]["done"] == 3 * 45 + 1
    assert client.post(change_path + "/undo", json={}).status_code == 200
    assert world.tagged("First") == sorted([*old, "rain 0"])
    assert world.tagged("Third") == sorted(old)
    assert not world.tagged("Fourth")


def test_search_preview_checks_more_than_the_count(world: World) -> None:
    old = world.load("old", ("rain cloud", 1), ("sun", 2))
    catch_up(world)
    client = world.browser()
    result = client.get(
        "/api/v1/search", params={"q": "rain", "filter": '{"kinds":["message"]}'}
    ).json()
    preview = post(client, "/preview", DRAFT)
    assert preview["rule"]["filter"] == result["filter"]
    assert (
        [one["key"] for one in preview["lists"]["add"]["items"]]
        == [one["key"] for one in result["items"]]
        == [old["rain cloud"]]
    )
    draft = DRAFT | {"id": preview["rule"]["id"], "token": preview["token"]}
    post(client, "/save", DRAFT, 409)
    post(client, "/save", draft | {"search": {"q": "cloud"}}, 409)
    world.load("old", ("rain shower", 3), ("sun", 2), version="2")
    catch_up(world)
    post(client, "/save", draft, 409)
    assert client.get(ROOT).json()["rules"] == []
    assert not world.tagged("Review")
    change(client, "rule", {}, status=400)
    change(client, "veto", True, old["sun"], status=400)


def test_the_preview_covers_every_page_and_undo_restores_both_slots(world: World) -> None:
    old = world.load("rain", *((f"rain {n}", n) for n in range(55)))
    catch_up(world)
    client = world.browser()
    preview = post(client, "/preview", DRAFT)
    part = preview["lists"]["add"]
    assert part["count"] == 55 and part["more"]
    edge = part["items"][-1]
    draft = DRAFT | {"id": preview["rule"]["id"], "token": preview["token"]}
    page = draft | {"after": edge["key"] + edge["recording"]}
    rest = post(client, "/preview", page)["lists"]["add"]
    assert not rest["more"]
    assert [item["key"] for item in part["items"] + rest["items"]] == [
        old[f"rain {n}"] for n in reversed(range(55))
    ]
    change(client, "tag", True, old["rain 0"], tag="Review")
    post(client, "/preview", page, 409)
    post(client, "/save", draft, 409)
    assert world.tagged("Review") == ["rain 0"]
    created = save(client, DRAFT)
    assert world.tagged("Review") == sorted([*old, "rain 0"])
    path = f"/api/v1/changes/{created['change']}"
    assert client.post(path + "/undo", json={}).status_code == 200
    assert client.get(ROOT).json()["rules"] == []
    assert world.tagged("Review") == ["rain 0"]
    assert client.post(path + "/redo", json={}).status_code == 200
    assert client.get(ROOT).json()["rules"] == [created["rule"]]
    assert world.tagged("Review") == sorted([*old, "rain 0"])


def test_sources_veto_new_load_and_history(world: World) -> None:
    old = world.load("old", ("rain cloud", 1), ("sun", 2))
    catch_up(world)
    client = world.browser()
    key = old["rain cloud"]
    item = pair(world, key)
    change(client, "tag", True, key, tag="Review")
    first = save(client, DRAFT)
    assert first["lists"]["already"]["items"][0]["key"] == key
    second = save(client, DRAFT | {"name": "Another"})
    one, two = first["rule"]["id"], second["rule"]["id"]
    path = f"/api/v1/edits/items/{key}"

    def tag():
        return client.get(path, params={"recording": item["recording"]}).json()["tags"][0]

    assert tag()["manual"]
    assert {rule["id"]: rule["name"] for rule in tag()["rules"]} == {one: "Weather", two: "Another"}
    assert world.tagged("Review") == ["rain cloud"] * 3
    exclusion = {"item": item, "tag": tag()["id"], "version": 1}
    veto = post(client, f"/{one}/exclude", exclusion)
    assert tag()["rules"] == [{"id": two, "name": "Another", "version": 1}]
    assert client.post(f"/api/v1/changes/{veto['change']}/undo", json={}).status_code == 200
    assert world.tagged("Review") == ["rain cloud"] * 3
    post(client, f"/{one}/exclude", exclusion)
    rerun = DRAFT | {"id": one, "version": 1}
    result = save(client, rerun)
    assert result["change"] is None
    assert result["lists"]["excluded"]["count"] == 1
    off = DRAFT | {"id": two, "name": "Another", "version": 1, "enabled": False}
    disabled = save(client, off)
    assert disabled["lists"]["remove"]["items"][0]["key"] == key
    assert tag()["manual"] and not tag()["automatic"]
    assert world.tagged("Review") == ["rain cloud"]
    post(client, "/preview", off, 409)
    revised = save(client, rerun | {"name": "Revised"})
    assert revised["rule"]["version"] == 2
    assert not tag()["automatic"]
    history = "/api/v1/changes"
    before = client.get(history).json()["changes"]
    world.load("new", ("rain again", 1), ("rain later", 2), ("clear", 3))
    catch_up(world)
    assert world.tagged("Review") == ["rain again", "rain cloud", "rain later"]
    changes = client.get(history).json()["changes"]
    assert changes[1:] == before
    assert changes[0]["edit"] == {"kind": "rule", "name": "Revised", "version": 2}
    catch_up(world)
    assert client.get(history).json()["changes"] == changes
    undo = client.post(f"{history}/{changes[0]['id']}/undo", json={})
    assert undo.status_code == 200 and undo.json()["counts"]["undone"] == 2
    catch_up(world)
    assert world.tagged("Review") == ["rain cloud"]
