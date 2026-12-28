"""Live events and sound share places in one viewer."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace

import httpx
import pytest
from starlette.applications import Starlette
from starlette.types import Message

from airsweeper.viewer.api import live
from airsweeper.viewer.errors import HANDLERS
from airsweeper.viewer.live import Live, off


@pytest.mark.parametrize(("first", "next_one"), [("events", "sound"), ("sound", "events")])
@pytest.mark.parametrize("end", ["disconnect", "cancel"])
def test_live_stream_places(
    monkeypatch: pytest.MonkeyPatch, first: str, next_one: str, end: str
) -> None:
    monkeypatch.setattr(live, "_STREAMS", 1, raising=False)
    app = Starlette(routes=live.routes, exception_handlers=HANDLERS)
    app.state.settings = SimpleNamespace(live="")
    started = asyncio.Event()
    disconnected = asyncio.Event()

    async def stream(self: Live, path: str, kind: str) -> AsyncIterator[bytes]:
        if path.startswith("/radios/off/"):
            raise off()

        async def pieces() -> AsyncIterator[bytes]:
            yield b"data: {}\n\n" if kind == "text/event-stream" else b"RIFF"
            if path.startswith("/radios/a/"):
                await asyncio.Event().wait()

        return pieces()

    monkeypatch.setattr(Live, "stream", stream)

    async def receive() -> Message:
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        if message.get("body"):
            started.set()

    async def run() -> None:
        scope = {"type": "http", "method": "GET", "path": f"/live/radios/a/{first}", "headers": []}
        async with (
            asyncio.timeout(5),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost"
            ) as client,
            asyncio.TaskGroup() as tasks,
        ):
            held = tasks.create_task(app(scope, receive, send))
            await started.wait()
            path = f"/live/radios/b/{next_one}"
            busy = await client.get(path)
            assert busy.status_code == 503
            assert busy.json()["error"]["code"] == "live_busy"
            assert busy.json()["error"]["retry"] is True
            if end == "disconnect":
                disconnected.set()
                await held
            else:
                held.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await held
            failed = await client.get(f"/live/radios/off/{next_one}")
            assert failed.json()["error"]["code"] == "live_off"
            reply = await client.get(path)
            assert reply.status_code == 200
            assert reply.content.startswith(b"RIFF" if next_one == "sound" else b"data: {}")

    asyncio.run(run())
