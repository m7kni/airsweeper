"""Undo and redo tell the truth about each item. All rows are invented."""

from __future__ import annotations

from typing import Any

from starlette.testclient import TestClient

from airsweeper.viewer.edits import items
from tests.viewer.test_edits import World, change, nine, world

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]

EVERY = [f"invented {n}" for n in range(9)]


def turn(client: TestClient, made: dict[str, Any], action: str, status: int = 200) -> Any:
    reply = client.post(f"/api/v1/changes/{made['id']}/{action}", json={})
    assert reply.status_code == status, reply.text
    return reply.json()


def test_a_later_tag_does_not_stop_undo(world: World) -> None:
    keys = nine(world)
    client = world.browser()
    wrong = change(client, "tag", True, *keys, tag="wrong")
    change(client, "tag", True, keys[4], tag="keep")
    assert world.tagged("wrong") == EVERY

    undone = turn(client, wrong, "undo")
    assert (undone["summary"], undone["retry"], undone["changes"]) == ("9 of 9 undone", False, [])
    assert world.tagged("wrong") == []
    assert world.tagged("keep") == ["invented 4"]
    assert turn(client, wrong, "undo", 409)["error"]["code"] == "nothing_to_do"


def test_a_tag_from_before_stays(world: World) -> None:
    keys = nine(world)
    client = world.browser()
    change(client, "tag", True, keys[0], tag="wrong")
    batch = change(client, "tag", True, *keys, tag="WRONG")
    assert batch["summary"] == "8 of 9 changed"
    assert [row["result"] for row in batch["changes"]].count("unchanged") == 1
    assert turn(client, batch, "undo")["summary"] == "8 of 8 undone"
    assert world.tagged("wrong") == ["invented 0"]


def test_part_undo_retry_and_redo(world: World) -> None:
    keys = nine(world)
    client = world.browser()
    batch = change(client, "correction", "A", *keys, subject="grade")
    later = change(client, "correction", "B", keys[3], subject="grade", was="A")

    part = turn(client, batch, "undo")
    assert (part["summary"], part["retry"]) == ("8 of 9 undone", True)
    [left] = part["changes"]
    assert left["item"]["key"] == keys[3]
    assert left["result"] == "done" and left["problem"]
    assert world.edits() == [("correction", "grade", "B", "invented 3")]
    listed = client.get("/api/v1/changes").json()["changes"][1]
    assert (listed["summary"], listed["counts"]["held"]) == ("8 of 9 undone", 1)

    # Redo only touches the eight that were undone.
    redone = turn(client, batch, "redo")
    assert redone["counts"]["done"] == 9
    values = {text: value for _, _, value, text in world.edits()}
    assert values == dict.fromkeys(EVERY, "A") | {"invented 3": "B"}
    turn(client, batch, "undo")

    # A retry fails for the same reason until the later change is out of the way.
    assert turn(client, batch, "undo")["summary"] == "8 of 9 undone"
    turn(client, later, "undo")
    assert world.edits() == [("correction", "grade", "A", "invented 3")]
    whole = turn(client, batch, "undo")
    assert (whole["summary"], whole["retry"]) == ("9 of 9 undone", False)
    assert world.edits() == []
    assert [(a["action"], a["changed"], a["left"]) for a in whole["attempts"]] == [
        ("undo", 8, 1),
        ("redo", 8, 0),
        ("undo", 8, 1),
        ("undo", 0, 1),
        ("undo", 1, 0),
    ]


def test_the_same_value_set_again_is_a_later_change(world: World) -> None:
    keys = nine(world)
    client = world.browser()
    first = change(client, "tag", True, *keys, tag="wrong")
    change(client, "tag", None, keys[0], tag="wrong")
    change(client, "tag", True, keys[0], tag="wrong")
    assert turn(client, first, "undo")["summary"] == "8 of 9 undone"
    assert world.tagged("wrong") == ["invented 0"]


def test_redo_leaves_a_newer_value(world: World) -> None:
    key = nine(world)[0]
    client = world.browser()
    note = change(client, "note", "old", key)
    turn(client, note, "undo")
    change(client, "note", "new", key)
    held = turn(client, note, "redo")
    assert (held["retry"], held["counts"]["undone"]) == (True, 1)
    assert world.edits() == [("note", "", "new", "invented 0")]


def test_undo_of_a_removal_and_of_a_name(world: World) -> None:
    keys = nine(world)
    client = world.browser()
    change(client, "tag", True, *keys, tag="wrong")
    removed = change(client, "tag", None, *keys[:5], tag="wrong")
    assert world.tagged("wrong") == EVERY[5:]
    turn(client, removed, "undo")
    assert world.tagged("wrong") == EVERY
    name = change(client, "name", "Example", subject="sensor::EX-101")
    turn(client, name, "undo")
    assert not [row for row in world.edits() if row[0] == "name"]


def moved(world: World, version: str, second: float) -> dict[str, str]:
    """Load the nine again, with number 1 at another time, or without it."""
    rows = [(f"invented {n}", second if n == 1 else n) for n in range(9)]
    return world.load("nine", *(row for row in rows if row[1] >= 0), version=version)


def test_undo_follows_an_item_that_moved_without_an_edit(world: World) -> None:
    keys = nine(world)
    client = world.browser()
    note = change(client, "note", "mine", keys[1])
    removed = change(client, "note", None, keys[1], was="mine")
    # It moves twice while it has no edit: once seen by the worker, and once not yet.
    moved(world, "2", 1.2)
    world.run(items.relink)
    moved(world, "3", 1.4)
    turn(client, removed, "undo")
    assert world.edits() == [("note", "", "mine", "invented 1")]

    # The same for redo.
    turn(client, note, "undo")
    moved(world, "4", 1.6)
    turn(client, note, "redo")
    assert world.edits() == [("note", "", "mine", "invented 1")]


def test_undo_on_an_item_that_is_gone_goes_on_the_list(world: World) -> None:
    keys = nine(world)
    client = world.browser()
    change(client, "note", "mine", keys[1])
    removed = change(client, "note", None, keys[1], was="mine")
    moved(world, "2", -1)
    assert world.run(items.look) == []
    assert turn(client, removed, "undo")["summary"] == "1 of 1 undone"
    assert [(row["key"], row["edits"]) for row in world.run(items.look)] == [(keys[1], ["note"])]


def test_redo_of_a_link_to_an_item_that_is_gone_goes_on_the_list(world: World) -> None:
    keys = nine(world)
    client = world.browser()
    change(client, "note", "mine", keys[1])
    moved(world, "2", 1.05)
    world.run(items.relink)
    link = client.get("/api/v1/changes").json()["changes"][0]
    turn(client, link, "undo")
    moved(world, "3", -1)
    turn(client, link, "redo")
    assert [row["edits"] for row in world.run(items.look)] == [["note"]]


def test_undo_while_the_search_copy_is_away(world: World) -> None:
    keys = nine(world)
    client = world.browser()
    change(client, "note", "mine", keys[1])
    removed = change(client, "note", None, keys[1], was="mine")
    world.pg.execute("DROP SCHEMA radio CASCADE")
    turn(client, removed, "undo")
    world.pg.execute("CREATE SCHEMA radio")
    world.build()
    moved(world, "2", 1.05)
    world.run(items.relink)
    assert world.edits() == [("note", "", "mine", "invented 1")]
