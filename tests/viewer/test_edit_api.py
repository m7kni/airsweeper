"""Owner edits through the viewer HTTP API, with invented items and a real worker."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from airsweeper.viewer.edits import items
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
