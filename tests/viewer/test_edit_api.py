"""Owner edits through the viewer HTTP API, with invented items and a real worker."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from airsweeper.viewer.edits import items, store
from tests.viewer.test_edits import World, change, nine, world
from tests.viewer.test_jobs import finished, start, until

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["start", "world"]


def pair(world: World, key: str) -> dict[str, str]:
    [recording] = world.pg.execute(
        """SELECT r.uid FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
        WHERE e.event_key=%s""",
        (key,),
    ).fetchone()
    return {"key": key, "recording": recording.hex}


def test_partial_edit_retries_only_the_failed_item(world: World, start: Callable) -> None:
    keys = nine(world)
    client = world.browser()
    chosen = client.post(
        "/api/v1/edits/selection", json={"items": [pair(world, key) for key in keys[:2]]}
    )
    assert chosen.status_code == 200 and chosen.json()["items"] == 2
    rows = [(f"invented {n}", n) for n in range(9)]
    world.load("nine", rows[0], *rows[2:], version="2")
    start()
    made = change(
        client, "tag", True, tag="Investigate", selection=chosen.json()["selection"], status=202
    )
    assert until(client, made["job"], finished)["state"] == "done"
    path = f"/api/v1/changes/{made['id']}"
    shown = client.get(path).json()
    assert shown["summary"] == "1 of 2 changed"
    assert shown["counts"]["failed"] == 1
    assert [one["key"] for one in shown["failures"]] == [keys[1]]
    assert world.tagged("Investigate") == ["invented 0"]

    # An intervening removal on the successful item must not be reversed by Retry.
    change(client, "tag", None, keys[0], tag="Investigate")
    world.load("nine", *rows, version="3")
    second = client.post(f"{path}/retry", json={})
    assert second.status_code == 202
    job = until(client, second.json()["job"], finished)
    assert (job["state"], job["progress"], job["total"]) == ("done", 1, 1)
    assert client.get(path).json()["failures"] == []
    assert world.tagged("Investigate") == ["invented 1"]


def test_two_requests_cannot_both_overwrite_the_same_note(world: World) -> None:
    key = nine(world)[0]
    first, second = world.browser(), world.browser()
    change(first, "note", "original note", key)
    barrier = Barrier(2, timeout=5)

    def save(client, note):
        barrier.wait()
        return client.post(
            "/api/v1/changes",
            json={
                "items": [where],
                "kind": "note",
                "value": note,
                "was": "original note",
            },
        )

    where = pair(world, key)
    with ThreadPoolExecutor(2) as pool:
        one = pool.submit(save, first, "invented one")
        two = pool.submit(save, second, "invented two")
        good, bad = sorted([one.result(15), two.result(15)], key=lambda r: r.status_code)
    assert (good.status_code, bad.status_code) == (200, 409)
    kept = good.json()["edit"]["value"]
    assert bad.json()["error"]["current"] == kept
    shown = first.get(f"/api/v1/edits/items/{key}", params={"recording": where["recording"]})
    assert shown.json()["note"] == kept


def test_same_key_races_and_survives_a_restart(world: World) -> None:
    where = pair(world, nine(world)[0])
    path = "/api/v1/changes"
    body = {"kind": "note", "value": "first", "items": [where], "was": None}
    headers = {"Idempotency-Key": "one-save"}
    barrier = Barrier(2, timeout=5)

    def save(client):
        barrier.wait()
        return client.post(path, json=body, headers=headers)

    clients = [world.browser(), world.browser()]
    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(save, clients, timeout=15)
    assert first.status_code == second.status_code == 200
    assert first.content == second.content
    assert world.edits() == [("note", "", "first", "invented 0")]
    for client in clients:
        world.clients.remove(client)
        client.__exit__(None, None, None)

    fresh = world.browser()
    assert [row["id"] for row in fresh.get(path).json()["changes"]] == [first.json()["id"]]
    change(fresh, "note", "later", where["key"], was="first")
    replay = fresh.post(path, json=dict(reversed(body.items())), headers=headers)
    assert (replay.status_code, replay.content) == (200, first.content)
    assert world.edits() == [("note", "", "later", "invented 0")]


def test_repeated_turns_keep_the_original_attempt_and_target(world: World) -> None:
    keys = nine(world)
    client = world.browser()
    path = "/api/v1/changes"
    older, newer = [change(client, "note", "keep", key)["id"] for key in keys[:2]]
    target = f"{path}/{newer}"
    for url, key, expected in (
        (f"{target}/undo", "one", []),
        (f"{target}/redo", "two", ["invented 1"]),
        (f"{path}/undo", "three", []),
    ):
        headers = {"Idempotency-Key": key}
        first = client.post(url, json={}, headers=headers)
        again = client.post(url, json={}, headers=headers)
        assert first.status_code == again.status_code == 200
        assert first.content == again.content and first.json()["id"] == newer
        assert [row[3] for row in world.edits()] == ["invented 0", *expected]
    for url, body in (
        (f"{target}/redo", {}),
        (f"{path}/{older}/undo", {}),
        (f"{target}/undo", {"extra": True}),
        (f"{path}/undo", {}),
    ):
        refused = client.post(url, json=body, headers={"Idempotency-Key": "one"})
        assert (
            refused.status_code == 409 and refused.json()["error"]["code"] == "idempotency_conflict"
        )
    assert world.edits() == [("note", "", "keep", "invented 0")]
    assert [a["action"] for a in client.get(target).json()["attempts"]] == ["undo", "redo", "undo"]


def test_bulk_replay_after_job_finishes(
    world: World, start: Callable, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = nine(world)
    client = world.browser()
    chosen = client.post(
        "/api/v1/edits/selection", json={"items": [pair(world, k) for k in keys[:2]]}
    )
    body = {"kind": "tag", "tag": "check", "value": True, "selection": chosen.json()["selection"]}
    path = "/api/v1/changes"
    headers = {"Idempotency-Key": "bulk"}
    first = client.post(path, json=body, headers=headers)
    assert first.status_code == 202
    start()
    assert until(client, first.json()["job"], finished)["state"] == "done"
    again = client.post(path, json=body, headers=headers)
    assert (again.status_code, again.content) == (202, first.content)
    assert [row["id"] for row in client.get(path).json()["changes"]] == [first.json()["id"]]
    assert world.tagged("check") == ["invented 0", "invented 1"]

    # Queue the turns too, without needing hundreds of items.
    monkeypatch.setattr(store, "BATCH", 1)
    for action, expected in (("undo", []), ("redo", ["invented 0", "invented 1"])):
        url = f"{path}/{first.json()['id']}/{action}"
        headers = {"Idempotency-Key": action}
        queued = client.post(url, json={}, headers=headers)
        assert queued.status_code == 202
        assert until(client, queued.json()["job"], finished)["state"] == "done"
        replay = client.post(url, json={}, headers=headers)
        assert (replay.status_code, replay.content) == (202, queued.content)
        assert world.tagged("check") == expected


def test_conflict_expiry_and_keyless_writes(world: World) -> None:
    keys = nine(world)
    client = world.browser()
    path = "/api/v1/changes"
    headers = {"Idempotency-Key": "send-once"}
    body = {"kind": "note", "items": [pair(world, keys[0])], "value": "saved"}
    for key in ("", "two words", "a" * 129):
        invalid = client.post(path, json=body, headers={"Idempotency-Key": key})
        assert (
            invalid.status_code == 400 and invalid.json()["error"]["code"] == "bad_idempotency_key"
        )
    first = client.post(path, json=body, headers=headers)
    assert first.status_code == 200
    for other in ({"was": None}, {"value": "other"}, {"items": [pair(world, keys[1])]}):
        refused = client.post(path, json=body | other, headers=headers)
        assert (
            refused.status_code == 409 and refused.json()["error"]["code"] == "idempotency_conflict"
        )
    assert world.edits() == [("note", "", "saved", "invented 0")]
    assert [row["id"] for row in client.get(path).json()["changes"]] == [first.json()["id"]]
    assert world.pg.execute(
        "SELECT expires BETWEEN now()+interval '23 hours' AND now()+interval '24 hours' FROM viewer.idempotency"
    ).fetchall() == [(True,)]
    world.pg.execute("UPDATE viewer.idempotency SET expires=now()-interval '1 second'")
    repeated = client.post(path, json=body, headers=headers)
    assert repeated.status_code == 200 and repeated.json()["id"] != first.json()["id"]
    one, two = [client.post(path, json=body).json()["id"] for _ in range(2)]
    assert one != two


def test_description_offers_optional_key_for_changes_and_turns(world: World) -> None:
    paths = world.browser().get("/api/v1/openapi.json").json()["paths"]
    for suffix in ("", "/undo", "/{id}/undo", "/{id}/redo"):
        write = paths[f"/api/v1/changes{suffix}"]["post"]
        headers = {p["name"]: p for p in write["parameters"] if p["in"] == "header"}
        assert headers["Origin"]["required"] and not headers["Idempotency-Key"]["required"]
        assert "409" in write["responses"]


def test_review_keeps_or_links_edits_by_public_item(world: World) -> None:
    keys = nine(world)
    gone, moved, target = (pair(world, keys[n]) for n in (0, 1, 2))
    client = world.browser()
    change(client, "note", "leave on the old item", keys[0])
    change(client, "note", "follow the new item", keys[1])
    world.load("nine", *((f"invented {n}", n) for n in range(2, 9)), version="2")
    world.run(items.relink)
    path = "/api/v1/edits/review"
    found = client.get(path).json()["items"]
    assert {one["key"] for one in found} == {gone["key"], moved["key"]}
    assert all(one["edits"] == ["note"] for one in found)
    assert client.post(path, json={"item": gone, "action": "keep"}).status_code == 200
    assert (
        client.post(path, json={"item": moved, "action": "link", "to": target}).status_code == 200
    )
    assert client.get(path).json()["items"] == []
    assert world.edits() == [
        ("note", "", "follow the new item", "invented 2"),
        ("note", "", "leave on the old item", None),
    ]
