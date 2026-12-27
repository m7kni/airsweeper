"""A second reading of a generated clip. No recordings or external decoders."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from importlib.util import find_spec
from uuid import uuid4

import numpy as np
import pytest

from airsweeper.synth import paging
from airsweeper.viewer import jobs
from airsweeper.viewer.errors import Problem
from tests.viewer.test_edits import world
from tests.viewer.test_media_catalogue import CENTRE, message, shelf
from tests.viewer.test_signal import Bench, Cut, bench

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["bench", "shelf", "world"]


def samples() -> bytes:
    iq = paging.adjacent_pages()
    both = np.pad(iq, (0, 2 * paging.RATE - len(iq)))
    return np.rint(both.view("f4") * 16384).astype("<i2").tobytes()


def test_second_reading_of_generated_clip() -> None:
    assert find_spec("airsweeper.viewer.redecode"), "No isolated clip decoder"
    from airsweeper.viewer import redecode

    spec = {"start_ms": 0, "end_ms": 2000, "offset_hz": 0, "mode": "normal", "decoder": "pocsag"}
    good = asyncio.run(redecode.decode(samples(), spec))
    assert good["text"] == paging.TEXT
    assert good["checked"] == "passed"
    assert good["rate"] == 1200
    assert good["checked_words"] == 16
    assert good["version"] > 0
    for change in ({"decoder": "flex"}, {"start_ms": 1000}):
        bad = asyncio.run(redecode.decode(samples(), spec | change))
        assert bad["checked"] == "no match"
        assert "text" not in bad


def second_samples() -> bytes:
    # A different transmission, shorter and stored at half the sample rate.
    iq = paging.adjacent_pages(address_errors=1)[::2].copy()
    padded = np.pad(iq, (0, 30_000 - len(iq)))
    return np.rint(padded.view("f4") * 8192).astype("<i2").tobytes()


def test_another_authorised_reading() -> None:
    from airsweeper.viewer import redecode

    spec = {
        "start_ms": 0,
        "end_ms": 1250,
        "offset_hz": 0,
        "mode": "normal",
        "decoder": "pocsag",
        "rate_hz": 24_000,
    }
    answer = asyncio.run(redecode.decode(second_samples(), spec))
    assert answer["checked"] == "passed"
    assert answer["text"] == paging.TEXT
    assert answer["rate"] == 1200


def generated() -> Cut:
    iq = np.frombuffer(samples(), "<i2").astype(np.float32).view(np.complex64) / 16384
    return Cut(
        20, 2, rate=paging.RATE, wave=lambda t: iq[np.rint((t - 20) * paging.RATE).astype(int)]
    )


def test_crash_and_memory_exhaustion(monkeypatch: pytest.MonkeyPatch) -> None:
    from airsweeper.viewer import redecode

    # A mapping requires address space but commits no physical memory even without the limit.
    for failure in ("import os; os.abort()", "import mmap; mmap.mmap(-1, 2**31); print('{}')"):
        with monkeypatch.context() as patch:
            patch.setattr(redecode, "_CHILD", failure)
            with pytest.raises(Problem, match="resource limit"):
                asyncio.run(redecode.decode(samples(), {}))
    spec = {"start_ms": 0, "end_ms": 2000, "offset_hz": 0, "mode": "normal", "decoder": "pocsag"}
    assert asyncio.run(redecode.decode(samples(), spec))["text"] == paging.TEXT


def test_read_cancel_and_reclassify(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    bench.load(message(20), message(40))
    bench.set(generated())
    key = bench.keys[f"{CENTRE} 20"]
    path = f"/api/v1/redecode/{bench.recording().hex}/{key}"
    store = bench.world
    assert store.browser().post(path, json={}).status_code == 403
    store.settings = replace(store.settings, synthetic_redecode=True)
    monkeypatch.setattr(jobs, "settings", store.settings)
    client = store.browser()
    with monkeypatch.context() as patch:
        patch.setenv("AIRSWEEPER_LISTEN", "0.0.0.0")
        assert client.post(path, json={}).status_code == 403
    assert client.get(path.replace(key, bench.keys[f"{CENTRE} 40"])).json()["why"]
    [clip] = client.get(path).json()["clips"]
    interval = {"start_ms": 0, "end_ms": 2000, "offset_hz": 0, "clip": clip}
    spec = interval | {"decoder": "pocsag", "mode": "normal"}
    for bad in ({"end_ms": 2001}, {"start_ms": True}, {"decoder": "shell"}, {"mode": "other"}):
        assert client.post(path, json=spec | bad).status_code == 400
    heard = [
        client.post(path + "/listen", json=interval | {"mode": m}).json() for m in ("AM", "FM")
    ]
    assert heard[0]["clip"] == heard[1]["clip"] == clip and heard[0]["pcm"] != heard[1]["pcm"]
    worker = uuid4()
    for cancel in (True, False):
        queued = client.post(path, json=spec)
        assert queued.status_code == 202, queued.text
        number = store.run(lambda conn: jobs.claim(conn, worker, "slow"))
        assert str(number) == queued.json()["id"]

        def advance(conn, number=number):
            return jobs.step(conn, number, worker)

        assert store.run(advance)
        assert store.run(advance)
        run = client.get(path).json()["runs"][0]
        assert run["progress"] == 2 and run["answer"] is None
        if cancel:
            client.post(f"/api/v1/jobs/{number}/cancel", json={}).raise_for_status()
        assert not store.run(advance)
    good, stopped = client.get(path).json()["runs"]
    assert stopped["state"] == "cancelled" and stopped["answer"] is None
    assert good["input"] == spec | {"recording": bench.recording().hex, "key": key}
    assert good["answer"]["text"] == paging.TEXT and good["answer"]["version"] > 0
    assert paging.TEXT not in client.get("/api/v1/jobs").text
    store.pg.execute("UPDATE event SET encrypted=true WHERE event_key=%s", (key,))
    assert paging.TEXT not in client.get(path).text
    assert client.post(path, json=spec).status_code == 403
    assert client.post(path + "/listen", json=interval | {"mode": "FM"}).status_code == 403


def test_another_clip_with_the_same_shape_is_not_allowed(bench: Bench) -> None:
    bench.load(message(20))
    bench.set(Cut(20, 2, rate=paging.RATE))
    bench.world.settings = replace(bench.world.settings, synthetic_redecode=True)
    client = bench.world.browser()
    path = f"/api/v1/redecode/{bench.recording().hex}/{bench.keys[f'{CENTRE} 20']}"
    [clip] = client.get(path).json()["clips"]
    reply = client.post(
        path + "/listen",
        json={"start_ms": 0, "end_ms": 2000, "offset_hz": 0, "clip": clip, "mode": "FM"},
    )
    assert reply.status_code == 403 and reply.json()["error"]["code"] == "not_example"


def test_excluded_clip(bench: Bench) -> None:
    bench.load(message(20))
    bench.set(
        generated(), skipped=(("message", "example", CENTRE, "format not wanted: example", 1),)
    )
    bench.world.settings = replace(bench.world.settings, synthetic_redecode=True)
    client = bench.world.browser()
    path = f"/api/v1/redecode/{bench.recording().hex}/{bench.keys[f'{CENTRE} 20']}"
    [(digest,)] = bench.world.pg.execute("SELECT sha256 FROM viewer_derived.clip").fetchall()
    reply = client.post(
        path,
        json={
            "start_ms": 0,
            "end_ms": 2000,
            "offset_hz": 0,
            "clip": digest[:32],
            "decoder": "pocsag",
            "mode": "normal",
        },
    )
    assert reply.status_code == 403 and reply.json()["error"]["code"] == "clip_refused"
    assert bench.item(CENTRE, 20).why == ["excluded"]
