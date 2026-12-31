"""A second reading of generated IQ, with a stand-in for the optional FLEX tool."""

from __future__ import annotations

import asyncio
import os
from dataclasses import replace
from importlib.util import find_spec
from pathlib import Path
from uuid import uuid4

import numpy as np
import pytest
from starlette.testclient import TestClient

from airsweeper.config import load
from airsweeper.synth import paging
from airsweeper.viewer import jobs
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.settings import resolve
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


def flex_iq() -> np.ndarray:
    iq, _ = paging.continuous_pages("flex", 2)
    return iq


@pytest.fixture
def flex_tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # The tool accepts either polarity. Only the synthetic phase with all 88
    # words checked may supply text, and only in the selected polarity.
    output = "\n".join(
        [
            f"FLEX_NEXT|time|1600/2|01.000.A|0001|S|ALN|flags|{paging.TEXT}",
            "FLEX_NEXT|1600/2|01.000.A|BCH|POS|0:88|1:0|2:0|U:0",
            "FLEX_NEXT|time|1600/2|01.000.B|0002|S|ALN|flags|bad page",
            "FLEX_NEXT|1600/2|01.000.B|BCH|POS|0:87|1:0|2:0|U:1",
        ]
    )
    executable = tmp_path / "multimon-ng"
    executable.write_text(f"#!/bin/sh\n/bin/cat >/dev/null\nprintf '%s\\n' '{output}'\n")
    executable.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    return executable


def paging_spec(decoder: str, seconds: int) -> dict:
    return {
        "decoder": decoder,
        "mode": "normal",
        "start_ms": 0,
        "end_ms": seconds * 1000,
        "offset_hz": 0,
    }


def pcm_bytes(iq: np.ndarray) -> bytes:
    return np.rint(iq.view("f4") * 16384).astype("<i2").tobytes()


@pytest.mark.parametrize("decoder", ["pocsag", "flex"])
def test_generated_paging_respects_selected_polarity(decoder: str, flex_tool: Path) -> None:
    from airsweeper.viewer import redecode

    iq, seconds = (flex_iq(), 4) if decoder == "flex" else (paging.adjacent_pages(), 2)
    spec = paging_spec(decoder, seconds)
    for conjugated in (False, True):
        data = pcm_bytes(iq.conj() if conjugated else iq)
        wrong, right = ("normal", "inverted") if conjugated else ("inverted", "normal")
        refused = asyncio.run(redecode.decode(data, spec | {"mode": wrong}))
        assert refused["checked"] == "no match"
        assert "text" not in refused
        answer = asyncio.run(redecode.decode(data, spec | {"mode": right}))
        assert answer["checked"] == "passed"
        assert answer["text"] == paging.TEXT


@pytest.mark.parametrize("extra", [False, True])
def test_generated_flex_returns_only_checked_text(
    flex_tool: Path, monkeypatch: pytest.MonkeyPatch, extra: bool
) -> None:
    from airsweeper.viewer import redecode

    if extra:
        folder = flex_tool.parent / "extras"
        folder.mkdir()
        flex_tool.rename(folder / flex_tool.name)
        monkeypatch.setenv("PATH", str(flex_tool.parent))
        monkeypatch.setenv("AIRSWEEPER_DECODER_DIR", str(folder))
    answer = asyncio.run(redecode.decode(pcm_bytes(flex_iq()), paging_spec("flex", 4)))
    assert answer["text"] == paging.TEXT
    assert answer["checked"] == "passed"
    assert "address" not in answer and "routing" not in answer


@pytest.mark.parametrize("missing", [False, True], ids=["failed", "missing"])
def test_generated_flex_tool_failure(
    flex_tool: Path, missing: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from airsweeper.viewer import redecode

    if missing:
        # Keep the installed tool, if any, out of this case's executable search path.
        flex_tool.unlink()
        monkeypatch.setenv("PATH", str(flex_tool.parent))
    else:
        flex_tool.write_text("#!/bin/sh\n/bin/cat >/dev/null\nexit 1\n")
    match = "Install multimon-ng" if missing else "resource limit"
    with pytest.raises(Problem, match=match):
        asyncio.run(redecode.decode(pcm_bytes(flex_iq()), paging_spec("flex", 4)))


def test_api_generated_flex_text_and_polarity(
    bench: Bench, flex_tool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    iq, start = flex_iq().conj(), 20
    bench.load(page_item(start, "flex"))
    bench.set(
        Cut(
            start,
            4,
            rate=paging.RATE,
            wave=lambda t: iq[np.rint((t - start) * paging.RATE).astype(int)],
        )
    )
    store = bench.world
    monkeypatch.setattr(jobs, "settings", store.settings)
    client = store.browser()
    key = bench.keys[f"{CENTRE} {start}"]
    path = f"/api/v1/redecode/{bench.recording().hex}/{key}"
    [clip] = client.get(path).json()["clips"]
    worker = uuid4()
    for mode in ("normal", "inverted"):
        queued = client.post(path, json=paging_spec("flex", 4) | {"clip": clip, "mode": mode})
        assert queued.status_code == 202
        number = store.run(lambda conn: jobs.claim(conn, worker, "slow"))
        assert str(number) == queued.json()["id"]

        def advance(conn, number=number):
            return jobs.step(conn, number, worker)

        assert [store.run(advance) for _ in range(3)] == [True, True, False]
    runs = {run["input"]["mode"]: run["answer"] for run in client.get(path).json()["runs"]}
    assert runs["normal"]["checked"] == "no match"
    assert runs["inverted"]["text"] == paging.TEXT
    assert "address" not in runs["inverted"]
    assert paging.TEXT not in client.get("/api/v1/jobs").text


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


def page_item(second: int, protocol: str = "pocsag") -> tuple:
    return ("First reading", "messages", protocol, CENTRE, second, {"seconds": 1})


def generated(*, shorter: bool = False) -> Cut:
    data, rate, start = (second_samples(), 24_000, 30) if shorter else (samples(), paging.RATE, 20)
    iq = np.frombuffer(data, "<i2").astype(np.float32).view(np.complex64) / 16384
    return Cut(
        start, len(iq) / rate, rate=rate, wave=lambda t: iq[np.rint((t - start) * rate).astype(int)]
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


def test_redecode_container_opt_in(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    bench.load(page_item(20))
    bench.set(generated())
    store = bench.world
    raw = load(store.config).viewer
    key = bench.keys[f"{CENTRE} 20"]
    path = f"/api/v1/redecode/{bench.recording().hex}/{key}"

    def browser(*, editing: bool = True) -> TestClient:
        store.settings = resolve(raw if editing else replace(raw, edit_dsn_file=""), store.folder)
        return store.browser()

    monkeypatch.delenv("AIRSWEEPER_ALLOW_REDECODE", raising=False)
    monkeypatch.setenv("AIRSWEEPER_LISTEN", "127.0.0.1")
    [clip] = browser().get(path).json()["clips"]
    spec = paging_spec("pocsag", 2) | {"clip": clip}

    def disabled(client: TestClient) -> None:
        reply = client.post(path, json=spec)
        assert reply.status_code == 403 and reply.json()["error"]["code"] == "disabled"
        assert set(client.get(path).json()) == {"why"}

    monkeypatch.setenv("AIRSWEEPER_LISTEN", "0.0.0.0")
    disabled(browser())
    monkeypatch.setenv("AIRSWEEPER_ALLOW_REDECODE", "true")
    client = browser()
    monkeypatch.setattr(jobs, "settings", store.settings)
    queued = client.post(path, json=spec)
    assert queued.status_code == 202, queued.text
    worker = uuid4()
    number = store.run(lambda conn: jobs.claim(conn, worker, "slow"))
    assert str(number) == queued.json()["id"]
    assert [store.run(lambda conn: jobs.step(conn, number, worker)) for _ in range(3)] == [
        True,
        True,
        False,
    ]
    [run] = client.get(path).json()["runs"]
    assert run["answer"]["checked"] == "passed" and run["answer"]["text"] == paging.TEXT

    disabled(browser(editing=False))
    monkeypatch.setenv("AIRSWEEPER_LISTEN", "127.0.0.1")
    monkeypatch.setenv("AIRSWEEPER_ALLOW_REDECODE", "false")
    disabled(browser())


def test_read_cancel_and_reclassify(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    bench.load(page_item(20), page_item(40))
    bench.set(generated())
    key = bench.keys[f"{CENTRE} 20"]
    path = f"/api/v1/redecode/{bench.recording().hex}/{key}"
    store = bench.world
    initial = store.settings
    store.settings = replace(initial, edit_dsn="")
    assert store.browser().post(path, json={}).status_code == 403
    store.settings = initial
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
    assert good["input"] == spec | {
        "recording": bench.recording().hex,
        "key": key,
        "rate_hz": 48000,
        "length_ms": 2000,
        "count": 96000,
        "first": 1920000,
        "centre_hz": CENTRE,
    }
    assert good["answer"]["text"] == paging.TEXT and good["answer"]["version"] > 0
    assert paging.TEXT not in client.get("/api/v1/jobs").text
    assert client.post(path, json=spec).status_code == 202
    pending = store.run(lambda conn: jobs.claim(conn, worker, "slow"))
    assert store.run(lambda conn: jobs.step(conn, pending, worker))
    store.pg.execute("UPDATE event SET encrypted=true WHERE event_key=%s", (key,))
    with pytest.raises(Problem) as refused:
        store.run(lambda conn: jobs.step(conn, pending, worker))
    assert refused.value.status == 403
    assert paging.TEXT not in client.get(path).text
    assert client.post(path, json=spec).status_code == 403
    assert client.post(path + "/listen", json=interval | {"mode": "FM"}).status_code == 403


def test_only_authorised_stored_clips(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    bench.load(page_item(20), page_item(30, "flex"), message(40), page_item(45), page_item(50))
    bench.set(
        generated(),
        generated(shorter=True),
        Cut(40, 2, rate=48_000),
        Cut(45, 2, rate=64_000),
        Cut(50, 9, rate=24_000),
    )
    store = bench.world
    monkeypatch.setattr(jobs, "settings", store.settings)
    client = store.browser()

    def path(at: int) -> str:
        return f"/api/v1/redecode/{bench.recording().hex}/{bench.keys[f'{CENTRE} {at}']}"

    [first] = client.get(path(20)).json()["clips"]
    listed = client.get(path(30)).json()
    [second] = listed["clips"]
    assert listed["formats"][second]["length_ms"] == 1250
    spec = {
        "clip": second,
        "start_ms": 0,
        "end_ms": 1250,
        "decoder": "pocsag",
        "offset_hz": 0,
        "mode": "normal",
    }
    assert client.post(path(30), json=spec | {"end_ms": 1251}).status_code == 400
    assert client.post(path(30), json=spec | {"clip": first}).status_code == 403
    for at in (40, 45, 50):
        assert client.get(path(at)).json()["why"]
        assert client.post(path(at), json=spec).status_code == 403
    assert client.post(path(30), json=spec).status_code == 202
    worker = uuid4()
    number = store.run(lambda conn: jobs.claim(conn, worker, "slow"))
    assert [store.run(lambda conn: jobs.step(conn, number, worker)) for _ in range(3)] == [
        True,
        True,
        False,
    ]
    [run] = client.get(path(30)).json()["runs"]
    assert run["input"]["rate_hz"] == 24_000 and run["answer"]["text"] == paging.TEXT
    store.pg.execute(
        "UPDATE event SET fields=fields || '{\"protected\":true}'::jsonb WHERE event_key=%s",
        (bench.keys[f"{CENTRE} 30"],),
    )
    assert paging.TEXT not in client.get(path(30)).text
    assert client.post(path(30), json=spec).status_code == 403


def test_range_packet_rule() -> None:
    from airsweeper.synth.burst_formats import framed
    from airsweeper.viewer import redecode
    from tests.test_packet_spec import SPEC

    data = pcm_bytes(framed(np.random.default_rng(19), 1, sync=0x0ABC))
    spec = {"mode": "normal", "rate_hz": 240000, "offset_hz": 0, "decoder": "all", "packet": SPEC}
    reply = asyncio.run(redecode.decode(data, spec))
    packets = [hit for hit in reply["hits"] if hit["reader"] == "packet"]
    assert len(packets) > 1
    assert all(hit["certainty"] == "measured" for hit in packets)
    assert {hit["facts"]["length"] for hit in packets} <= {25, 28}
    assert len({hit["facts"]["sample"] for hit in packets}) == len(packets)


def test_range_readers(bench: Bench) -> None:
    """Two rates in one cut, independent of the original message's family."""
    from tests.test_packet_spec import SPEC
    from tests.viewer.test_signal import RATE

    bench.load(message(20))
    fs = paging.RATE
    iq = np.concatenate([paging.crossing_pages(speed)[29 * fs : 31 * fs] for speed in (1200, 2400)])
    bench.set(Cut(20, 4, rate=fs, wave=lambda t: iq[np.rint((t - 20) * fs).astype(int)]))
    key = bench.keys[f"{CENTRE} 20"]
    client = bench.world.browser()
    path = f"/api/v1/recordings/{bench.recording().hex}"
    params = {"frequency": CENTRE, "first": 20 * RATE, "samples": 4 * RATE, "guard": key}
    [clip] = client.get(path + "/clips", params=params).json()["clips"]
    params["clip"] = clip["clip"]
    request = {"mode": "normal"}
    url = path + "/read-clip"
    reply = client.post(url, params=params, json=request)
    assert reply.status_code == 200, reply.text
    assert reply.headers["cache-control"] == "no-store"
    assert set(reply.json()["readers"]) == {"pocsag", "flex", "packet-fec", "lj1200", "dsc-vhf"}
    hits = reply.json()["hits"]
    assert [h["facts"]["rate"] for h in hits if h["reader"] == "pocsag"] == [1200, 2400]
    assert paging.TEXT not in reply.text
    half = params | {"samples": 2 * RATE}
    reply = client.post(url, params=half, json=request | {"packet": SPEC})
    assert "packet" in reply.json()["readers"]
    assert [h["facts"]["rate"] for h in reply.json()["hits"]] == [1200]
    assert client.post(url, params=params, json=request | {"packet": "oops"}).status_code == 400
    bench.world.pg.execute("UPDATE event SET encrypted=true WHERE event_key=%s", (key,))
    assert client.post(url, params=params, json=request).status_code == 403


def test_excluded_clip(bench: Bench) -> None:
    bench.load(page_item(20))
    bench.set(generated(), skipped=(("message", "pocsag", CENTRE, "format not wanted: pocsag", 1),))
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
