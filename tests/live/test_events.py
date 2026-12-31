"""Read live event and waterfall responses with slow and broken ASGI transports."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from starlette.requests import ClientDisconnect
from starlette.testclient import TestClient
from starlette.types import Message as Packet
from starlette.types import Scope

from airsweeper.config import load
from airsweeper.live.app import create_app
from airsweeper.live.service import Message, Service
from airsweeper.live.waterfall import decode_frame, encode_frame
from tests.live.programs import Bench
from tests.live.simulated import RADIO_COMMAND, VOICE_HZ
from tests.live.waiting import until


def _scope(version: str, stream: str = "events") -> Scope:
    return {
        "type": "http",
        "asgi": {"spec_version": version},
        "http_version": "1.1",
        "method": "GET",
        "path": f"/v1/radios/a/{stream}",
        "client": ("127.0.0.1", 9000),
        "headers": [(b"host", b"localhost"), (b"x-airsweeper-viewer", b"1")],
    }


def test_sse_keeps_control_events_under_spectrum_backpressure(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AIRSWEEPER_LOCKS", bench.env["AIRSWEEPER_LOCKS"])
    services: list[Service] = []
    app = create_app(bench.folder, load(bench.folder.config), ready=services.append)
    warning = {"at": "2000-01-01T00:00:00+00:00", "seconds": 3, "message": "A planned recording."}
    released = {"reason": "a planned recording needs the radio", "planned": True}

    async def read() -> None:
        station = services[0].station("a")
        written: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        permits: asyncio.Queue[None] = asyncio.Queue()
        disconnected = asyncio.Event()

        async def receive() -> Packet:
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def send(packet: Packet) -> None:
            if packet["type"] == "http.response.start":
                assert packet["status"] == 200
                assert dict(packet["headers"])[b"content-type"].startswith(b"text/event-stream")
            elif body := packet.get("body"):
                event, data, blank, end = body.decode().split("\n")
                assert (
                    event.startswith("event: ")
                    and data.startswith("data: ")
                    and not blank
                    and not end
                )
                written.put_nowait((event[7:], json.loads(data[6:])))
                await permits.get()  # the next frame cannot be written until the client reads

        def flood(first: int, end: int) -> None:
            for row in range(first, end):
                station._tell(Message("spectrum", {"low_hz": 100, "high_hz": 200, "db": [row]}))

        async with asyncio.timeout(5):
            response = asyncio.ensure_future(app(_scope("2.3"), receive, send))
            try:
                assert (await written.get())[0] == "status"
                station._tell(Message("warning", warning))
                flood(0, 200)
                station._tell(Message("released", released))
                station._tell(None)  # the radio reader stops sound when it gives up the radio
                flood(200, 400)  # a new stream of spectrum while this client is still blocked

                controls = []
                spectrum = []
                while True:
                    permits.put_nowait(None)
                    kind, data = await written.get()
                    if kind in ("warning", "released"):
                        controls.append((kind, data))
                    elif kind == "spectrum":
                        spectrum.extend(data["db"])
                        if spectrum[-1] == 399:
                            break
                assert controls == [("warning", warning), ("released", released)], (
                    "warning and released must survive spectrum backpressure"
                )
                assert spectrum == [399], (
                    "a slow client should see the latest spectrum, not a backlog"
                )
            finally:
                disconnected.set()
                await response

    with TestClient(app) as client:
        assert client.portal is not None
        client.portal.call(read)


def test_slow_waterfall_skips_stale_rows_without_delaying_other_clients(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AIRSWEEPER_LOCKS", bench.env["AIRSWEEPER_LOCKS"])
    services: list[Service] = []
    app = create_app(bench.folder, load(bench.folder.config), RADIO_COMMAND, ready=services.append)

    async def read() -> None:
        station = services[0].station("a")
        fast, slow = asyncio.Queue[int](), asyncio.Queue[int]()
        permits = asyncio.Semaphore(0)

        async def receive() -> Packet:
            raise AssertionError("ASGI 2.4 reports a disconnect through send")

        async def stream(rows: asyncio.Queue[int], started: asyncio.Event) -> None:
            async def send(packet: Packet) -> None:
                if packet["type"] == "http.response.start":
                    assert packet["status"] == 200
                    assert dict(packet["headers"])[b"content-type"] == b"application/octet-stream"
                    started.set()
                elif body := packet.get("body"):
                    assert int.from_bytes(body[:4], "little") == len(body) - 4
                    rows.put_nowait(decode_frame(body[4:]).sequence)
                    if rows is slow:
                        await permits.acquire()  # the slow client is still writing this row

            await app(_scope("2.4", "waterfall"), receive, send)

        def publish(sequence: int) -> None:
            row = encode_frame(
                sequence=sequence,
                centre_hz=1_000_000,
                rate_hz=250_000,
                peak_db=[-12],
                mean_db=[-22],
            )
            station._tell(Message("spectrum", {}, row))

        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            fast_started, slow_started = asyncio.Event(), asyncio.Event()
            fast_response = tasks.create_task(stream(fast, fast_started))
            tasks.create_task(stream(slow, slow_started))
            await fast_started.wait()
            await slow_started.wait()
            publish(0)
            assert await fast.get() == await slow.get() == 0
            for sequence in range(1, 5):
                publish(sequence)
                assert await fast.get() == sequence
            permits.release()
            assert await slow.get() == 4, "a slow waterfall should skip stale rows"

            publish(5)
            station._tell(Message("released", {}))
            publish(6)
            await fast_response  # release wakes an idle stream and ends it
            permits.release()  # release also ends a blocked stream after its write
        assert fast.empty() and slow.empty(), "no more waterfall rows may follow release"

    with TestClient(app) as client:
        assert client.portal is not None
        client.portal.call(read)


def test_sse_frees_the_listener_when_a_blocked_write_disconnects(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench.idle = 1
    bench.settings()
    for key in ("AIRSWEEPER_LOCKS", "SIMULATED"):
        monkeypatch.setenv(key, bench.env[key])
    app = create_app(bench.folder, load(bench.folder.config), RADIO_COMMAND)

    async def break_stream() -> ClientDisconnect:
        async def receive() -> Packet:
            raise AssertionError("ASGI 2.4 reports a disconnect through send")

        async def send(packet: Packet) -> None:
            if packet["type"] == "http.response.body":
                assert packet["body"].startswith(b"event: status\n")
                raise BrokenPipeError

        async with asyncio.timeout(5):
            with pytest.raises(ClientDisconnect) as error:
                await app(_scope("2.4"), receive, send)
        return error.value

    with TestClient(
        app, base_url="http://localhost", headers={"X-Airsweeper-Viewer": "1"}
    ) as client:
        tuned = client.post("/v1/radios/a/tune", json={"hz": VOICE_HZ, "mode": "nfm"})
        assert tuned.json()["state"] == "listening"
        assert client.portal is not None
        # Keep the failed send traceback alive, as a server can when reporting the error.
        disconnected = client.portal.call(break_stream)
        until(
            lambda: client.get("/v1/status").json()["radios"][0]["state"] == "free",
            5,
            "the radio to go idle after the SSE writer disconnects",
        )
        assert disconnected.__traceback__ is not None
