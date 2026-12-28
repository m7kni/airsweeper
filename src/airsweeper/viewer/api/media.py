"""The audio of a call, by public identifier. Which calls may be heard is decided in viewer.files."""

from __future__ import annotations

import re
from collections.abc import AsyncGenerator

from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from airsweeper.viewer import files, joined
from airsweeper.viewer.api.summary import _open
from airsweeper.viewer.errors import Problem


def _which(request: Request) -> tuple[str, str]:
    return request.path_params["key"], request.query_params.get("recording", "")


def _range(request: Request, audio: files.Audio | files.StoredAudio) -> tuple[int, int] | None:
    """The first and last byte asked for. None means the whole file, as for several ranges."""
    size = audio.size
    asked = re.fullmatch(r"bytes=([0-9]{0,18})-([0-9]{0,18})", request.headers.get("range", ""))
    if not asked or asked[0] == "bytes=-" or request.method != "GET":
        return None
    if request.headers.get("if-range", audio.etag) != audio.etag:
        return None  # the player holds a part of other audio
    first, last = asked[1], asked[2]
    if not first:
        start, stop = max(0, size - int(last)), size - 1
    else:
        start, stop = int(first), min(size - 1, int(last)) if last else size - 1
        if last and int(last) < start:
            return None
    if start >= size:
        raise Problem("bad_range", "The file is shorter than that.", 416)
    return start, stop


class _Stream(StreamingResponse):
    def __init__(
        self,
        body: AsyncGenerator[bytes],
        space: files.Space,
        status: int,
        headers: dict[str, str],
        media_type: str,
    ) -> None:
        super().__init__(body, status, headers, media_type)
        self._pieces = body
        self._space = space

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # A failed send can leave the generator suspended at a yield.
            try:
                await self._pieces.aclose()
            finally:
                self._space.free()


async def _pieces(audio: files.Audio, start: int, end: int) -> AsyncGenerator[bytes]:
    for at in range(start, end, files.CHUNK):
        yield bytes(memoryview(audio.data)[at : min(end, at + files.CHUNK)])


async def _stored_pieces(
    audio: files.StoredAudio, start: int, end: int, part: bytes
) -> AsyncGenerator[bytes]:
    while True:
        yield part
        start += len(part)
        if start >= end:
            break
        part = await audio.read(start, min(files.CHUNK, end - start))


def _selection(
    request: Request, found: files.Audio | files.StoredAudio, media_type: str
) -> Response | tuple[int, int, int, dict[str, str]]:
    headers = {"accept-ranges": "bytes"}
    if found.etag is not None:
        headers["etag"] = found.etag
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
    if request.method == "HEAD":
        return Response(headers=headers, media_type=media_type)
    return start, stop + 1, 206 if part else 200, headers


async def audio(request: Request) -> Response:
    """Play a call. The original is the default, and copy=cleaned asks for the cleaned copy."""
    copy = request.query_params.get("copy", "original")
    if copy not in ("original", "cleaned"):
        raise Problem("bad_copy", "The copy is original or cleaned.")
    found = await request.app.state.files.playback(
        *_which(request), cleaned=copy == "cleaned", head=request.method == "HEAD"
    )
    media_type = "audio/mpeg"
    selection = _selection(request, found, media_type)
    if isinstance(selection, Response):
        return selection
    start, end, status, headers = selection
    # While asking for the next piece, the response can still refer to the previous one.
    space = files.Space(min(2 * files.CHUNK, end - start))
    try:
        first = await found.read(start, min(files.CHUNK, end - start))
        return _Stream(_stored_pieces(found, start, end, first), space, status, headers, media_type)
    except BaseException:
        space.free()
        raise


def stream(request: Request, found: files.Audio, media_type: str = "audio/mpeg") -> Response:
    """Serve already rendered audio, keeping it in the memory budget until the reply ends."""
    selection = _selection(request, found, media_type)
    if isinstance(selection, Response):
        found.space.free()
        return selection
    start, end, status, headers = selection
    return _Stream(_pieces(found, start, end), found.space, status, headers, media_type)


async def conversation(request: Request) -> Response:
    """Download one version of every turn in playback order."""
    copies = request.query_params.getlist("copy")
    if copies not in (["original"], ["cleaned"]):
        raise Problem("bad_copy", "Choose either original or cleaned audio.")
    [copy] = copies
    async with _open(request) as conn:
        turns = await joined.turns(conn, *_which(request))
    made = await joined.prepare(request.app.state.files, turns, cleaned=copy == "cleaned")
    reply = stream(request, made)
    if reply.status_code < 400:
        reply.headers["content-disposition"] = f'attachment; filename="conversation-{copy}.mp3"'
    return reply


async def state(request: Request) -> JSONResponse:
    """Say whether the audio of a call can be played, and if not, why."""
    return JSONResponse(await request.app.state.files.audio_state(*_which(request)))


async def clean(request: Request) -> JSONResponse:
    """Make the cleaned copy of an analogue call, once."""
    await request.app.state.files.clean(*_which(request))
    return JSONResponse(await request.app.state.files.audio_state(*_which(request)))


routes = [
    Route("/items/{key}/audio", audio),
    Route("/items/{key}/conversation/audio", conversation),
    Route("/items/{key}/audio/state", state),
    Route("/items/{key}/audio/cleaned", clean, methods=["POST"]),
]
