"""Live radio. The viewer passes everything on, so a browser never contacts the radio computer."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime

from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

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
    return JSONResponse(found | {"available": True, "reason": "", "checked": checked})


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
    Route(f"{_RADIO}/events", events, middleware=[Middleware(_StreamPlace)]),
    Route(f"{_RADIO}/sound", sound, middleware=[Middleware(_StreamPlace)]),
    Route(f"{_RADIO}/tune", tune, methods=["POST"]),
    Route(f"{_RADIO}/release", release, methods=["POST"]),
    Route(f"{_RADIO}/record", record, methods=["POST"]),
    Route("/live/recordings/{id}", recording),
    Route("/live/recordings/{id}/saved", saved),
    Route("/live/recordings/{id}/stop", stop, methods=["POST"]),
]
