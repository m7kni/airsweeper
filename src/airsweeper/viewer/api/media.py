"""The audio of a call, by public identifier. Which calls may be heard is decided in viewer.files."""

from __future__ import annotations

import re

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from airsweeper.viewer.errors import Problem
from airsweeper.viewer.files import Audio


def _which(request: Request) -> tuple[str, str]:
    return request.path_params["key"], request.query_params.get("recording", "")


def _range(request: Request, audio: Audio) -> tuple[int, int] | None:
    """The first and last byte asked for. None means the whole file, as for several ranges."""
    size = len(audio.data)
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


async def audio(request: Request) -> Response:
    """Play a call. The original is the default, and copy=cleaned asks for the cleaned copy."""
    copy = request.query_params.get("copy", "original")
    if copy not in ("original", "cleaned"):
        raise Problem("bad_copy", "The copy is original or cleaned.")
    found = await request.app.state.files.audio(*_which(request), cleaned=copy == "cleaned")
    headers = {"accept-ranges": "bytes", "etag": f'"{found.digest}"'}
    size = len(found.data)
    try:
        part = _range(request, found)
    except Problem as problem:
        reply = problem.reply()
        reply.headers["content-range"] = f"bytes */{size}"
        return reply
    if part is None:
        return Response(found.data, headers=headers, media_type="audio/mpeg")
    start, stop = part
    headers["content-range"] = f"bytes {start}-{stop}/{size}"
    return Response(found.data[start : stop + 1], 206, headers, "audio/mpeg")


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
