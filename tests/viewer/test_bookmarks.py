"""A sample window survives a fresh decode but is not a permit to read samples."""

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest

from airsweeper.viewer.api import bookmarks
from airsweeper.viewer.edits import items
from airsweeper.viewer.media import catalogue, signal
from tests.viewer.test_signal import CENTRE, RATE, Bench, Cut, bench, message, shelf, world

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["bench", "shelf", "world"]


def test_saved_window_after_item_moves(monkeypatch: pytest.MonkeyPatch) -> None:
    """The catalogue has a cut at the bookmark but none at the new item."""
    uid, key = Bench.recording(), "a" * 64
    view = {
        "recording": uid.hex,
        "key": key,
        "frequency": CENTRE,
        "first": 20 * RATE,
        "samples": 960,
        "clip": "b" * 32,
    }
    moved = catalogue._Asked(uid, CENTRE, 20 * RATE + 9600, 21 * RATE, "message", "example", 1)
    known = catalogue._Set(1, RATE, RATE)
    monkeypatch.setattr(catalogue, "_set", AsyncMock(return_value=known))
    monkeypatch.setattr(
        catalogue, "_item", AsyncMock(return_value=(moved, known, catalogue.Found(why=["other"])))
    )

    # An exclusion on the saved range must be reported, not the absence of a clip at the new item.
    async def lookup(conn, known, asked):
        if (asked.recording, asked.freq_hz, asked.first, asked.stop) == (
            uid,
            CENTRE,
            20 * RATE,
            20 * RATE + 960,
        ):
            return catalogue.Found(why=["excluded"])
        return catalogue.Found(why=["other"])

    monkeypatch.setattr(catalogue, "_look", lookup)
    result = asyncio.run(signal._find(AsyncMock(), bookmarks._where(view)))
    assert [why["code"] for why in result.why] == ["excluded"], "bookmark missed the saved window"


def test_bookmark_beyond_retained_interval(bench: Bench) -> None:
    bench.load(message(20, seconds=0.01))
    bench.set(Cut(20, 0.04))
    client = bench.world.browser()
    [clip] = bench.of("clips", CENTRE, 20).json()["clips"]
    view = {
        "recording": bench.recording().hex,
        "key": bench.keys[f"{CENTRE} 20"],
        "frequency": CENTRE,
        "clip": clip["clip"],
        "first": 20 * RATE,
        "samples": 1920,
        "start": 20 * RATE + 6,
        "stop": 20 * RATE + 966,
        "low": CENTRE - 4000,
        "high": CENTRE + 4000,
        "lower": CENTRE - 500,
        "upper": CENTRE + 500,
        "symbols": 12,
        "contrast": 1,
    }
    value = {
        "views": [view, view],
        "locks": {"time": False, "width": False, "contrast": False},
        "note": "Short cut",
    }
    saved = client.post("/api/v1/bookmarks", json=value)
    assert saved.status_code == 200, saved.text
    url = f"/api/v1/bookmarks/{saved.json()['id']}"
    bench.load(message(20.1, seconds=0.01), version="2")
    bench.world.run(items.relink)
    moved = bench.keys[f"{CENTRE} 20"]
    assert moved != view["key"]
    assert bench.of("clips", CENTRE, 20).json()["clips"] == []
    assert bench.stretch("clips", CENTRE, 20, 0.02).json()["clips"][0]["clip"] == view["clip"]
    restored = client.get(url).json()
    assert restored["views"] == [view | {"key": moved}] * 2
    for side in "AB":
        download = client.get(f"{url}/{side}/clip.sigmf-meta")
        assert download.status_code == 200, "bookmark lost the retained cut after relinking"
        [mark] = download.json()["annotations"]
        assert (mark["core:sample_start"], mark["core:sample_count"]) == (1, 160)
    assert client.post("/api/v1/bookmarks", json=restored).status_code == 200
    bench.world.pg.execute("UPDATE radio.event SET encrypted=true WHERE event_key=%s", (moved,))
    for side in "AB":
        assert client.get(f"{url}/{side}/clip.sigmf-meta").status_code == 403
    assert client.post("/api/v1/bookmarks", json=restored).status_code == 409
    # The encryption is outside the retained cut. The linked item's own policy still binds
    # the browser's raw reads and both ordinary downloads, not just the annotation.
    assert bench.stretch("clips", CENTRE, 20, 0.02).json()["clips"][0]["clip"] == view["clip"]
    for name in ("clips", "trace", "redraw", "measure"):
        reply = bench.stretch(name, CENTRE, 20, 0.02, guard=moved, clip=view["clip"]).json()
        assert reply["why"][0]["code"] == "encrypted"
        assert not reply.get("clips") and reply.get("source") != "raw"
    for name in ("clip.sigmf-data", "clip.sigmf-meta"):
        reply = bench.stretch(name, CENTRE, 20, 0.02, guard=moved, clip=view["clip"], status=403)
        assert bench.failed(reply) == "encrypted"


def test_bookmark_after_reprocessing(bench: Bench) -> None:
    bench.load(message(20))
    bench.set(Cut(19, 3))
    client = bench.world.browser()
    [clip] = bench.of("clips", CENTRE, 20).json()["clips"]
    key = bench.keys[f"{CENTRE} 20"]
    side: dict[str, Any] = {
        "key": key,
        "recording": bench.recording().hex,
        "clip": clip["clip"],
        "frequency": CENTRE,
        "first": 20 * RATE,
        "samples": RATE,
        "start": 20 * RATE + 6,
        "stop": 20 * RATE + 966,
        "low": CENTRE - 4000,
        "high": CENTRE + 4000,
        "lower": CENTRE - 500,
        "upper": CENTRE + 500,
        "symbols": None,
        "contrast": 1.2,
    }
    span = {**side, "key": "", "symbols": 12}
    value = {
        "views": [side, span],
        "note": "Invented burst",
        "locks": {"time": True, "span": True, "width": False, "contrast": True},
    }
    path = "/api/v1/bookmarks"
    empty = client.get(path)
    assert empty.status_code == 200, f"listing bookmarks returned {empty.status_code}"
    assert empty.json() == {"bookmarks": [], "after": None}
    assert (
        client.post(path, json={**value, "locks": {**value["locks"], "span": 1}}).status_code == 400
    )
    for bad in (
        {"symbols": 0},
        {"first": 18 * RATE, "samples": 3 * RATE},
        {"lower": CENTRE + 500},
        {"clip": "wrong"},
    ):
        assert client.post(path, json={**value, "views": [span, side | bad]}).status_code == 400
    assert (
        client.post(
            "/api/v1/changes", json={"kind": "bookmark", "subject": "x", "value": value}
        ).status_code
        == 400
    )
    saved = client.post(path, json=value)
    assert saved.status_code == 200, saved.text
    public = saved.json()["id"]
    url = f"{path}/{public}"
    assert client.get(url).json() == value
    single = client.post(path, json={**value, "views": [span], "note": "Another window"})
    assert single.status_code == 200, single.text
    listing = client.get(path, params={"limit": 1}).json()
    [latest] = listing["bookmarks"]
    assert latest["id"] == single.json()["id"]
    assert latest["note"] == "Another window"
    assert latest["frequencies_hz"] == [CENTRE]
    assert listing["after"]
    rest = client.get(path, params={"limit": 1, "after": listing["after"]}).json()
    [previous] = rest["bookmarks"]
    assert previous == {
        "id": public,
        "note": value["note"],
        "frequencies_hz": [CENTRE, CENTRE],
        "at": previous["at"],
    }
    assert previous["at"] <= latest["at"] and rest["after"] is None
    first_page = client.get(path, params={"limit": 1})
    head = client.head(path, params={"limit": 1})
    assert head.status_code == 200 and not head.content
    assert head.headers["content-length"] == first_page.headers["content-length"]
    assert client.get(path, params={"after": "not-a-cursor"}).status_code == 400
    bench.load(message(20.05), version="2")
    bench.world.run(items.relink)
    moved = bench.keys[f"{CENTRE} 20"]
    assert moved != key
    assert client.get(url).json() == {**value, "views": [side | {"key": moved}, span]}
    download = f"{url}/B/clip.sigmf-meta"
    meta = client.get(download).json()
    [mark] = [a for a in meta["annotations"] if a.get("airsweeper:bookmark") == public]
    # Recording at 96 kHz, cut at 16 kHz with one second of lead-in.
    assert (mark["core:sample_start"], mark["core:sample_count"]) == (16001, 160)
    assert mark["airsweeper:symbols"] == 12 and mark["core:comment"] == value["note"]
    bench.world.pg.execute("UPDATE radio.event SET encrypted=true WHERE event_key=%s", (moved,))
    assert client.get(download).status_code == 403
