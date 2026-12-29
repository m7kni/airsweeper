"""Shared tag changes through the viewer, with hand and automatic edits."""

import pytest
from starlette.testclient import TestClient

from tests.viewer.test_alerts import enable, inbox
from tests.viewer.test_edit_api import pair
from tests.viewer.test_edits import World, change, world
from tests.viewer.test_refresh import catch_up, follow_edits
from tests.viewer.test_rules import DRAFT, save

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]

ROOT = "/api/v1/edits/tags"


def tags(client: TestClient) -> dict:
    return {row["name"]: row for row in client.get(ROOT).json()["tags"]}


def preview(client: TestClient, tag: dict, **draft) -> dict:
    reply = client.post(f"{ROOT}/{tag['id']}/preview", json=draft)
    assert reply.status_code == 200, "Shared tag changes need a checked preview: " + reply.text
    result = reply.json()
    assert result["items"] == tag["items"]
    return draft | {"token": result["token"]}


def apply(client: TestClient, tag: dict, draft: dict, status: int = 200) -> dict:
    reply = client.post(f"{ROOT}/{tag['id']}/save", json=draft)
    assert reply.status_code == status, reply.text
    return reply.json()


def test_shared_tag_rename_and_merge_preserve_sources(world: World) -> None:
    client = world.browser()
    keys = world.load("example", ("rain", 1), ("sun", 2))
    catch_up(world)
    change(client, "tag", True, keys["rain"], tag="Review")
    change(client, "tag", True, *keys.values(), tag="Weather")
    rule = save(client, DRAFT)["rule"]
    enable(client, count=1, name="Shared", search={"q": "tag:review"})
    saved = "/api/v1/edits/saved-searches"
    address = {"tag": ["REVIEW"], "q": ['-tag:review text:"review"']}
    assert client.post(saved, json={"name": "Example", "filters": address}).status_code == 201
    old = tags(client)["Review"]
    assert old["items"] == 1
    rename = preview(client, old, action="rename", name="Check later")
    apply(client, old, rename | {"name": "Different"}, 409)
    apply(client, old, rename)
    renamed = tags(client)["Check later"]
    assert renamed["id"] == old["id"]
    assert inbox(client)["Shared"]["filter"]["tags"] == ["Check later"]
    [search] = client.get(saved).json()["searches"]
    assert search["filters"] == {"tag": ["Check later"], "q": ['-tag:"Check later" text:"review"']}
    target = tags(client)["Weather"]
    merge = preview(client, renamed, action="merge", target=target["id"])
    result = apply(client, renamed, merge)
    assert tags(client) == {"Weather": target}
    [updated] = client.get("/api/v1/rules").json()["rules"]
    assert updated["tag"] == "Weather" and updated["version"] > rule["version"]
    assert inbox(client)["Shared"]["filter"]["tags"] == ["Weather"]
    assert world.pg.execute(
        "SELECT source,value FROM viewer.edit WHERE kind='tag' AND source<>'hand'"
    ).fetchall() == [(rule["id"], {"name": rule["name"], "version": rule["version"]})]
    history = client.get(f"/api/v1/changes/{result['change']}").json()
    assert history["source"] == "hand" and history["at"]
    assert history["edit"]["value"]["action"] == "merge"
    assert client.post(f"/api/v1/changes/{result['change']}/undo", json={}).status_code == 409
    # Deletion must not silently broaden stored searches or leave a rule recreating the tag.
    assert (
        client.post(f"{ROOT}/{target['id']}/preview", json={"action": "delete"}).status_code == 409
    )
    world.load("later", ("later rain", 3))
    catch_up(world)
    assert tags(client)["Weather"]["items"] == 3 and len(tags(client)) == 1


def test_shared_tag_search_rows_follow_memberships_through_refresh(world: World) -> None:
    client = world.browser()
    keys = world.load("example", ("rain", 1), ("sun", 2))
    catch_up(world)
    change(client, "tag", True, keys["rain"], tag="Review")
    change(client, "tag", True, keys["sun"], tag="Weather")
    follow_edits(world)

    def indexed():
        return world.pg.execute(
            "SELECT tags FROM viewer_derived.search_item WHERE kind='message' ORDER BY t"
        ).fetchall()

    assert indexed() == [(["Review"],), (["Weather"],)]
    old, target = tags(client)["Review"], tags(client)["Weather"]
    apply(client, old, preview(client, old, action="merge", target=target["id"]))
    assert indexed() == [(["Weather"],), (["Weather"],)]
    follow_edits(world)
    assert indexed() == [(["Weather"],), (["Weather"],)]
    merged = tags(client)["Weather"]
    apply(client, merged, preview(client, merged, action="delete"))
    follow_edits(world)
    assert indexed() == [([],), ([],)]


def test_merged_slot_survives_undo_without_protecting_unrelated_items(world: World) -> None:
    client = world.browser()
    keys = world.load("example", ("rain", 1), ("sun", 2))
    catch_up(world)
    change(client, "tag", True, keys["rain"], tag="Review")
    added = change(client, "tag", True, *keys.values(), tag="Weather")
    old, target = tags(client)["Review"], tags(client)["Weather"]
    apply(client, old, preview(client, old, action="merge", target=target["id"]))

    undo = client.post(f"/api/v1/changes/{added['id']}/undo", json={})
    assert undo.status_code == 200, undo.text
    assert world.tagged("Weather") == ["rain"], "Undo lost the merged hand tag"
    assert undo.json()["counts"]["held"] == 1
    assert undo.json()["counts"]["undone"] == 1


def test_merged_slot_survives_undo_of_an_earlier_exclusion(world: World) -> None:
    client = world.browser()
    keys = world.load("example", ("rain", 1))
    catch_up(world)
    item = pair(world, keys["rain"])
    rule = save(client, DRAFT)["rule"]

    def exclude(rule: dict, tag: dict) -> str:
        reply = client.post(
            f"/api/v1/rules/{rule['id']}/exclude",
            json={"item": item, "tag": tag["id"], "version": rule["version"]},
        )
        assert reply.status_code == 200, reply.text
        return reply.json()["change"]

    old = tags(client)["Review"]
    exclude(rule, old)
    updated = save(
        client, DRAFT | {"id": rule["id"], "version": rule["version"], "tag": "Weather"}
    )["rule"]
    target = tags(client)["Weather"]
    excluded = exclude(updated, target)
    apply(client, old, preview(client, old, action="merge", target=target["id"]))

    undo = client.post(f"/api/v1/changes/{excluded}/undo", json={})
    assert undo.status_code == 200, undo.text
    assert not world.tagged("Weather"), "Undo restored a tag despite the merged exclusion"
    assert undo.json()["counts"]["held"] == 2
    world.load("example", ("rain", 1), version="2")
    catch_up(world)
    assert not world.tagged("Weather"), "The rule lost the merged exclusion on reload"


def test_shared_tag_merge_moves_exclusions_even_without_an_active_tag(world: World) -> None:
    client = world.browser()
    keys = world.load("example", ("rain", 1), ("sun", 2))
    catch_up(world)
    change(client, "tag", True, keys["sun"], tag="Clouds")
    rule = save(client, DRAFT)["rule"]
    old, target = tags(client)["Review"], tags(client)["Clouds"]
    response = client.post(
        f"/api/v1/rules/{rule['id']}/exclude",
        json={"item": pair(world, keys["rain"]), "tag": old["id"], "version": rule["version"]},
    )
    assert response.status_code == 200
    assert tags(client)["Review"]["items"] == 0
    # The affected count still includes the item with the exclusion.
    apply(client, old, preview(client, old, action="merge", target=target["id"]))
    world.load("example", ("rain", 1), ("sun", 2), version="2")
    catch_up(world)
    assert world.tagged("Clouds") == ["sun"]
    assert world.pg.execute(
        "SELECT subject,source FROM viewer.edit WHERE kind='veto'"
    ).fetchall() == [(target["id"], rule["id"])]


def test_retired_tag_cannot_be_revived_by_undoing_rule_removal(world: World) -> None:
    client = world.browser()
    keys = world.load("example", ("rain", 1), ("sun", 2))
    catch_up(world)
    change(client, "tag", True, keys["sun"], tag="Weather")
    rule = save(client, DRAFT)["rule"]
    old, target = tags(client)["Review"], tags(client)["Weather"]
    url = f"/api/v1/rules/{rule['id']}"
    excluded = client.post(
        url + "/exclude",
        json={"item": pair(world, keys["rain"]), "tag": old["id"], "version": rule["version"]},
    )
    assert excluded.status_code == 200, excluded.text
    off = save(client, DRAFT | {"id": rule["id"], "version": rule["version"], "enabled": False})[
        "rule"
    ]
    removed = client.request("DELETE", url, json={"version": off["version"]})
    assert removed.status_code == 200, removed.text
    apply(client, old, preview(client, old, action="merge", target=target["id"]))
    undo = client.post(f"/api/v1/changes/{removed.json()['change']}/undo", json={})
    assert undo.status_code == 200, undo.text
    # Exercise the stale definition on versions that still allow its restoration.
    for restored in client.get("/api/v1/rules").json()["rules"]:
        save(
            client,
            DRAFT | {"id": restored["id"], "version": restored["version"], "tag": restored["tag"]},
        )
    world.load("example", ("rain", 1), ("sun", 2), version="2")
    catch_up(world)
    assert not world.tagged("Review"), "Undo revived the retired tag on an excluded item"
    assert undo.json()["counts"]["held"] == 1
    assert client.get("/api/v1/rules").json()["rules"] == []
    assert tags(client) == {"Weather": target}
    assert world.pg.execute(
        "SELECT subject,source FROM viewer.edit WHERE kind='veto'"
    ).fetchall() == [(target["id"], rule["id"])]


@pytest.mark.parametrize("action", ["rename", "merge", "delete"])
def test_retired_tag_blocks_only_affected_saved_search_history(world: World, action: str) -> None:
    client = world.browser()
    keys = world.load("example", ("rain", 1), ("sun", 2))
    catch_up(world)
    change(client, "tag", True, keys["rain"], tag="Review")
    change(client, "tag", True, keys["sun"], tag="Weather")
    old, target = tags(client)["Review"], tags(client)["Weather"]
    url = "/api/v1/edits/saved-searches"

    def make(name, filters):
        reply = client.post(url, json={"name": name, "filters": filters})
        assert reply.status_code == 201, reply.text
        return reply.json()

    def turn(change_id, direction):
        reply = client.post(f"/api/v1/changes/{change_id}/{direction}", json={})
        assert reply.status_code == 200, reply.text
        return reply.json()["counts"]["held"]

    saved = make("Typed", {"q": ['-tag:"REVIEW"']})["saved"]
    removed = client.request("DELETE", f"{url}/{saved['id']}", json=saved)
    assert removed.status_code == 200, removed.text
    exact = make("Exact", {"tag": ["review"]})
    other = make("Other", {"tag": ["Weather"], "q": ['text:"tag:Review"']})
    assert turn(exact["id"], "undo") == turn(other["id"], "undo") == 0
    options = {"merge": {"target": target["id"]}, "rename": {"name": "Check"}, "delete": {}}
    apply(client, old, preview(client, old, action=action, **options[action]))
    assert turn(other["id"], "redo") == 0
    assert turn(removed.json()["id"], "undo") == 1, "Undo restored a retired typed tag"
    assert turn(exact["id"], "redo") == 1, "Redo restored a retired exact tag"
    assert client.get(url).json()["searches"] == [other["saved"]]


def test_retired_tag_rule_redo_checks_compiled_conditions(world: World) -> None:
    client = world.browser()
    keys = world.load("example", ("rain", 1))
    catch_up(world)
    change(client, "tag", True, keys["rain"], tag="Review")
    old = tags(client)["Review"]
    draft = DRAFT | {"tag": "Filed", "enabled": False, "search": {"filter": {"tags": ["review"]}}}
    path = f"/api/v1/changes/{save(client, draft)['change']}"
    assert client.post(path + "/undo", json={}).status_code == 200
    apply(client, old, preview(client, old, action="delete"))
    # A new tag with the same name does not inherit the old definition.
    change(client, "tag", True, keys["rain"], tag="Review")
    assert client.post(path + "/redo", json={}).json()["counts"]["held"] == 1, (
        "Redo reused a deleted tag"
    )
    fresh = f"/api/v1/changes/{save(client, draft)['change']}"
    assert client.post(fresh + "/undo", json={}).status_code == 200
    assert client.post(fresh + "/redo", json={}).json()["counts"]["held"] == 0


def test_shared_tag_delete_rechecks_count_and_blocks_stale_redo(world: World) -> None:
    client = world.browser()
    keys = world.load("example", ("rain", 1), ("sun", 2))
    catch_up(world)
    change(client, "tag", True, keys["rain"], tag="Review")
    old = tags(client)["Review"]
    draft = preview(client, old, action="delete")
    added = change(client, "tag", True, keys["sun"], tag="Review")
    apply(client, old, draft, 409)
    current = tags(client)["Review"]
    assert current["items"] == 2
    path = f"/api/v1/changes/{added['id']}"
    assert client.post(path + "/undo", json={}).status_code == 200
    apply(client, old, preview(client, old, action="delete"))
    assert not tags(client)
    assert client.get(path).json()["edit"]["tag"] == "Review"
    assert client.post(path + "/redo", json={}).json()["counts"]["held"] == 1
    assert world.pg.execute("SELECT count(*) FROM viewer.edit WHERE kind='tag'").fetchone() == (0,)
