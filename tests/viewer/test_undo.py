"""Undo and redo tell the truth about each item. All rows are invented."""

from __future__ import annotations

from typing import Any

from starlette.testclient import TestClient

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
