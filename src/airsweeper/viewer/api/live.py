"""Live radio. The viewer passes everything on, so a browser never contacts the radio computer."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator
from contextlib import aclosing, suppress
from datetime import UTC, datetime

from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route, WebSocketRoute
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.websockets import WebSocket, WebSocketDisconnect

from airsweeper import packs
from airsweeper.live.waterfall import decode_frame
from airsweeper.viewer import refresh
from airsweeper.viewer.api.summary import _hertz, _open, _rows
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.live import Live
from airsweeper.viewer.paging import stamp

_NAMES = {"radio": re.compile(r"[A-Za-z0-9-]{1,64}"), "id": re.compile(r"[A-Za-z0-9_-]{1,120}")}
_BODY = 4096
_STREAMS = 16  # Room for eight pages taking both events and sound.


class _StreamPlace:
    """Hold a place from opening the radio connection to the end of the response."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        state = scope["app"].state
        places = getattr(state, "live_streams", None)
        if places is None:
            state.live_streams = places = asyncio.BoundedSemaphore(_STREAMS)
        if places.locked():
            if scope["type"] == "websocket":
                await WebSocket(scope, receive, send).close()
                return
            raise Problem(
                "live_busy", "All live streams are in use. Try again later.", 503, retry=True
            )
        async with places:
            await self.app(scope, receive, send)


def _live(request: Request) -> Live:
    return Live(request.app.state.settings.live)


def _name(request: Request, kind: str) -> str:
    """A name from the address becomes part of another address, so only plain ones go on."""
    name = request.path_params[kind]
    if not _NAMES[kind].fullmatch(name):
        raise Problem("not_found", "There is nothing at this address.", 404)
    return name


async def _pass(request: Request, path: str) -> JSONResponse:
    raw = b""
    async for piece in request.stream():
        raw += piece
        if len(raw) > _BODY:
            raise Problem("too_large", "That is too much.", 413)
    try:
        body = json.loads(raw or b"{}")
    except ValueError as error:
        raise Problem("not_json", "A change must be sent as JSON.") from error
    result = await _live(request).ask("POST", path, body)
    request.app.state.notices.send("recording")
    return JSONResponse(result)


async def status(request: Request) -> JSONResponse:
    """Say what each radio is doing, or that the radio computer is off."""
    checked = stamp(datetime.now(UTC))
    try:
        found = await _live(request).ask("GET", "/status")
    except Problem as problem:
        reason = problem.body["error"]["message"]
        return JSONResponse(
            {
                "available": False,
                "reason": reason,
                "radios": [],
                "recordings": [],
                "checked": checked,
            }
        )
    return JSONResponse(
        found
        | {
            "available": True,
            "reason": "",
            "checked": checked,
            "live_streams": request.app.state.settings.live_streams,
        }
    )


async def marks(request: Request) -> JSONResponse:
    """UK allocations and the latest sweep's identified signals, not live identifications."""
    low, high = _hertz(request, "low"), _hertz(request, "high")
    if low is None or high is None or not 0 < high - low <= 10_000_000:
        raise Problem("bad_band", "Choose a band of at most 10 MHz.")
    bands = [
        {"low": band.low_hz, "high": band.high_hz, "name": band.name}
        for band in packs.bandplan("uk").bands
        if band.low_hz < high and band.high_hz > low
    ]
    signals = []
    async with _open(request) as conn:
        if await refresh.existing(conn, "viewer_derived.sweep_signal"):
            signals = await _rows(
                conn,
                """SELECT hz,type FROM viewer_derived.sweep_signal
                WHERE sweep=(SELECT id FROM viewer_derived.sweep ORDER BY imported DESC,id LIMIT 1)
                AND hz >= %(low)s AND hz < %(high)s AND NOT hidden
                AND (scan='main' OR additional) AND confidence IN ('decoded','measured')
                ORDER BY hz,key LIMIT 100""",
                {"low": low, "high": high},
            )
    return JSONResponse({"bands": bands, "signals": signals})


async def events(request: Request) -> StreamingResponse:
    """Stream the state, spectrum and warnings of one radio."""
    pieces = await _live(request).stream(
        f"/radios/{_name(request, 'radio')}/events", "text/event-stream"
    )

    async def lines() -> AsyncIterator[bytes]:
        async for piece in pieces:
            yield piece
        yield b"\n\nevent: lost\ndata: {}\n\n"  # the page must ask again, and show that it does not know

    return StreamingResponse(lines(), media_type="text/event-stream")


async def relay_stream(socket: WebSocket) -> None:
    """Relay binary rows or PCM, never accept a command from this socket."""
    kind = "audio" if socket.url.path.endswith("/audio") else "waterfall"
    label = socket.path_params["radio"]
    settings = socket.app.state.settings
    if not settings.live_streams or not _NAMES["radio"].fullmatch(label):
        await socket.close()
        return
    await socket.accept()
    stereo = kind == "audio" and socket.query_params.get("stereo") == "1"

    async def relay() -> None:
        suffix = "?stereo=1" if stereo else ""
        frames = Live(settings.live).frames(f"/radios/{label}/{kind}{suffix}")
        async with aclosing(frames):
            async for frame in frames:
                if kind == "audio":
                    rate = int.from_bytes(frame[1:5], "little")
                    stride = 4 if frame[0] & 0x80 else 2
                    if (
                        not 5 + stride <= len(frame) <= 3205
                        or (len(frame) - 5) % stride
                        or frame[0] not in ((0, 1, 0x80, 0x81) if stereo else (0, 1))
                        or not 8000 <= rate <= 48000
                    ):
                        raise ValueError("invalid live PCM")
                else:
                    row = decode_frame(frame)
                    # Browsers without a native Zstd decoder use the raw ASWF variant.
                    if socket.query_params.get("codec") != "zstd":
                        frame = frame[:5] + b"\x00" + frame[6:24] + row.peak + row.mean
                async with asyncio.timeout(2):
                    await socket.send_bytes(frame)

    sender = asyncio.create_task(relay())
    closed = asyncio.create_task(socket.receive())
    try:
        await asyncio.wait((sender, closed), return_when=asyncio.FIRST_COMPLETED)
        if not closed.done():
            with suppress(Problem, ValueError, TimeoutError, WebSocketDisconnect):
                await sender
            with suppress(WebSocketDisconnect):
                await socket.close()
    finally:
        sender.cancel()
        closed.cancel()
        await asyncio.gather(sender, closed, return_exceptions=True)


async def sound(request: Request) -> StreamingResponse:
    """Stream the sound of one radio as WAV."""
    path = f"/radios/{_name(request, 'radio')}/sound"
    return StreamingResponse(await _live(request).stream(path, "audio/wav"), media_type="audio/wav")


async def tune(request: Request) -> JSONResponse:
    """Listen at a frequency (hz, mode and an optional gain). Refused when it would spoil a recording."""
    return await _pass(request, f"/radios/{_name(request, 'radio')}/tune")


async def release(request: Request) -> JSONResponse:
    """Give a radio back."""
    return await _pass(request, f"/radios/{_name(request, 'radio')}/release")


async def record(request: Request) -> JSONResponse:
    """Record what a radio receives now, for some seconds."""
    return await _pass(request, f"/radios/{_name(request, 'radio')}/record")


async def recording(request: Request) -> JSONResponse:
    """Say how one recording ended and how far its processing is."""
    return JSONResponse(await _live(request).ask("GET", f"/recordings/{_name(request, 'id')}"))


async def saved(request: Request) -> JSONResponse:
    """Find the public recording keys of the parts already imported for this live pass."""
    name = _name(request, "id")
    async with request.app.state.db.read() as conn:
        rows = await conn.execute(
            """SELECT uid FROM radio.recording
               WHERE setup->'capture'->>'pass_name' = %s ORDER BY start, uid""",
            (name,),
        )
        return JSONResponse({"recordings": [uid.hex async for (uid,) in rows]})


async def stop(request: Request) -> JSONResponse:
    """Stop one recording by its identifier and say which it was."""
    return await _pass(request, f"/recordings/{_name(request, 'id')}/stop")


_RADIO = "/live/radios/{radio}"
routes = [
    Route("/live", status),
    Route("/live/marks", marks),
    Route(f"{_RADIO}/events", events, middleware=[Middleware(_StreamPlace)]),
    WebSocketRoute(f"{_RADIO}/waterfall", relay_stream, middleware=[Middleware(_StreamPlace)]),
    WebSocketRoute(f"{_RADIO}/audio", relay_stream, middleware=[Middleware(_StreamPlace)]),
    Route(f"{_RADIO}/sound", sound, middleware=[Middleware(_StreamPlace)]),
    Route(f"{_RADIO}/tune", tune, methods=["POST"]),
    Route(f"{_RADIO}/release", release, methods=["POST"]),
    Route(f"{_RADIO}/record", record, methods=["POST"]),
    Route("/live/recordings/{id}", recording),
    Route("/live/recordings/{id}/saved", saved),
    Route("/live/recordings/{id}/stop", stop, methods=["POST"]),
]
