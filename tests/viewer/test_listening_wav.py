"""Memory ownership across the listening route and the audio response."""

from __future__ import annotations

import asyncio
import hashlib
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import httpx
import numpy as np
import pytest
from starlette.applications import Starlette
from starlette.types import Message, Scope

from airsweeper.synth.base import fm
from airsweeper.viewer import files, listening
from airsweeper.viewer.api import listening as api
from airsweeper.viewer.errors import HANDLERS
from airsweeper.web.plates import wav


class Search:
    """Only the current listening round, without starting a database server."""

    @asynccontextmanager
    async def read(self):
        yield self

    async def execute(self, query: str, parameters: tuple | dict = ()):
        if "GROUP BY t.id" in query:
            row = (parameters[0], "Test", "sound", datetime.now(UTC), uuid4(), 7, 1, 0)
        elif "FROM pg_class" in query:
            row = (True,)
        else:
            assert "SELECT s.key,s.recording,s.choices" in query
            row = ("item", uuid4(), [{"models": ["Original"]}] * 3)

        async def fetchone():
            return row

        return SimpleNamespace(fetchone=fetchone)


def test_cached_wav_stays_charged_until_last_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    tone = fm(np.full(320, 800.0), 16000).real
    rendered = wav(tone, 16000)
    size = len(rendered)
    monkeypatch.setattr(listening, "version", lambda data, version: rendered)
    monkeypatch.setattr(api, "_WAV_CACHE_BYTES", size)  # only one slot fits
    app = Starlette(routes=api.routes, exception_handlers=HANDLERS)
    app.state.db = Search()

    async def source(item: str, recording: str) -> files.Audio:
        data = b"invented decoder input"
        return files.Audio(
            len(data),
            hashlib.sha256(data).hexdigest(),
            False,
            bytearray(data),
            files.Space(len(data)),
        )

    app.state.files = SimpleNamespace(audio=source)
    test = uuid4()

    def path(slot: int) -> str:
        return f"/listening/{test}/1/audio/{slot}"

    async def hold(started: asyncio.Event, finish: asyncio.Event) -> None:
        async def receive() -> Message:
            return await asyncio.Future()

        async def send(message: Message) -> None:
            if message.get("more_body"):
                assert message["body"] == rendered
                started.set()
                await finish.wait()

        scope: Scope = {
            "type": "http",
            "method": "GET",
            "path": path(1),
            "headers": [],
            "asgi": {"version": "3.0", "spec_version": "2.4"},
        }
        await app(scope, receive, send)

    async def run() -> None:
        before = files.Space._held
        async with (
            asyncio.timeout(5),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            ) as client,
        ):
            part = await client.get(path(1), headers={"Range": "bytes=0-3"})
            assert part.status_code == 206 and part.content == b"RIFF"
            assert files.Space._held == before + size, (
                "cached WAV lost its reservation after the first reply"
            )
            head = await client.head(path(1))
            assert head.status_code == 200 and head.headers["content-length"] == str(size)
            bad = await client.get(path(1), headers={"Range": f"bytes={size}-"})
            assert bad.status_code == 416 and files.Space._held == before + size

            first, second, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
            async with asyncio.TaskGroup() as tasks:
                cancelled = tasks.create_task(hold(first, finish))
                completes = tasks.create_task(hold(second, finish))
                await first.wait()
                await second.wait()
                assert files.Space._held == before + size  # both replies share the charge

                other = await client.get(path(2))  # evicts the active slot
                assert other.status_code == 200 and other.content == rendered
                assert files.Space._held == before + 2 * size
                cancelled.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await cancelled
                assert files.Space._held == before + 2 * size
                finish.set()
                await completes
                assert files.Space._held == before + size  # only the new slot remains

    asyncio.run(run())
