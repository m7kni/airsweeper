"""The audio of a call, by public identifier. Which calls may be heard is decided in viewer.files."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator

from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from airsweeper.viewer.errors import Problem
from airsweeper.viewer.files import CHUNK, Audio


def _which(request: Request) -> tuple[str, str]:
    return request.path_params["key"], request.query_params.get("recording", "")


def _range(request: Request, audio: Audio) -> tuple[int, int] | None:
    """The first and last byte asked for. None means the whole file, as for several ranges."""
    size = audio.size
    asked = re.fullmatch(r"bytes=([0-9]{0,18})-([0-9]{0,18})", request.headers.get("range", ""))
    if not asked or asked[0] == "bytes=-" or request.method != "GET":
        return None
    if request.headers.get("if-range", f'"{audio.digest}"') != f'"{audio.digest}"':
        return None  # the player holds a part of other audio
    first, last = asked[1], asked[2]
    if not first:
        start, stop = max(0, size - int(last)), size - 1
    else:
        start, stop = int(first), min(size - 1, int(last)) if last else size - 1
        if last and int(last) < start:
            return None
    if start >= size:
        raise Problem("bad_range", "The audio is shorter than that.", 416)
    return start, stop


async def _pieces(audio: Audio, start: int, end: int) -> AsyncIterator[bytes]:
    """Send piece by piece, so that a slow player keeps the audio here, where it is counted."""
    for at in range(start, end, CHUNK):
        yield bytes(memoryview(audio.data)[at : min(end, at + CHUNK)])


async def audio(request: Request) -> Response:
    """Play a call. The original is the default, and copy=cleaned asks for the cleaned copy."""
    copy = request.query_params.get("copy", "original")
    if copy not in ("original", "cleaned"):
        raise Problem("bad_copy", "The copy is original or cleaned.")
    found = await request.app.state.files.audio(*_which(request), cleaned=copy == "cleaned")
    return stream(request, found)


def stream(request: Request, found: Audio, media_type: str = "audio/mpeg") -> Response:
    """Keep checked audio in the memory budget while serving the requested byte range."""
    headers = {"accept-ranges": "bytes", "etag": f'"{found.digest}"'}
    size = found.size
    try:
        part = _range(request, found)
    except Problem as problem:
        reply = problem.reply()
        reply.headers["content-range"] = f"bytes */{size}"
        return reply
    start, stop = part or (0, size - 1)
    if part:
        headers["content-range"] = f"bytes {start}-{stop}/{size}"
    headers["content-length"] = str(stop + 1 - start)
    end = start if request.method == "HEAD" else stop + 1
    body = _pieces(found, start, end)
    return StreamingResponse(body, 206 if part else 200, headers, media_type)


async def state(request: Request) -> JSONResponse:
    """Say whether the audio of a call can be played, and if not, why."""
    return JSONResponse(await request.app.state.files.audio_state(*_which(request)))


async def clean(request: Request) -> JSONResponse:
    """Make the cleaned copy of an analogue call, once."""
    await request.app.state.files.clean(*_which(request))
    return JSONResponse(await request.app.state.files.audio_state(*_which(request)))


routes = [
    Route("/items/{key}/audio", audio),
    Route("/items/{key}/audio/state", state),
    Route("/items/{key}/audio/cleaned", clean, methods=["POST"]),
]
