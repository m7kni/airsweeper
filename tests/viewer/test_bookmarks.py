"""A sample window survives a fresh decode but is not a permit to read samples."""

from typing import Any

from airsweeper.viewer.edits import items
from tests.viewer.test_signal import CENTRE, RATE, Bench, Cut, bench, message, shelf, world

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["bench", "shelf", "world"]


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
        "locks": {"time": True, "width": False, "contrast": True},
    }
    path = "/api/v1/bookmarks"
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
