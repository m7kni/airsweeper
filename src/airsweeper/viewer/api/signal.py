"""Spectra, traces and raw clips by public identifier. viewer.media.signal decides what may be shown.

A place is an item, or a frequency with a range of samples of a recording. The same addresses
exist below both.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import AsyncIterator

from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from airsweeper.viewer import ids
from airsweeper.viewer.api.media import _selection, _Stream
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.files import CHUNK
from airsweeper.viewer.media.signal import MOST_POINTS, Signals, View, Where, held

_PLACE = ("recording", "frequency", "first", "samples", "clip", "guard")
_MOST = 1 << 53


def _signals(request: Request) -> Signals:
    state = request.app.state
    if not hasattr(state, "signals"):
        state.signals = Signals(state.settings, state.db)
    return state.signals


def _only(request: Request, *known: str) -> None:
    """Refuse what is not known. Leaving it out in silence would show another picture."""
    given = [name for name, _ in request.query_params.multi_items()]
    if set(given) - set(known) or len(given) > len(set(given)):
        message = f"Give each of these at most once: {', '.join(known) or 'nothing'}."
        raise Problem("bad_setting", message)


def _number(request: Request, name: str) -> float | None:
    text = request.query_params.get(name)
    if text is None:
        return None
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or abs(value) > _MOST:
        raise Problem("bad_number", f"{name} must be a number.")
    return value


def _count(request: Request, name: str, least: int = 1) -> int | None:
    text = request.query_params.get(name)
    if text is None:
        return None
    if not (text.isascii() and text.isdigit() and len(text) < 16 and least <= int(text)):
        raise Problem("bad_number", f"{name} must be a whole number, {least} or more.")
    return int(text)


def _where(request: Request) -> Where:
    first, samples = _count(request, "first", 0), _count(request, "samples")
    if (first is None) != (samples is None):
        raise Problem("bad_range", "Give first and samples together.")
    clip = request.query_params.get("clip", "")
    guard = request.query_params.get("guard")
    if item := request.path_params.get("key"):
        if guard is not None:
            raise Problem("bad_setting", "An item already checks its own clip policy.")
        if "frequency" in request.query_params:
            raise Problem("bad_setting", "An item has its own frequency.")
        within = request.query_params.get("recording", "")
        return Where(within, ids.item(item), 0, first, samples or 0, clip)
    freq = _count(request, "frequency")
    if freq is None or first is None or samples is None:
        raise Problem("bad_range", "Give frequency, first and samples.")
    if "recording" in request.query_params:
        raise Problem("bad_setting", "The address already names the recording.")
    return Where(
        request.path_params["uid"],
        "",
        freq,
        first,
        samples,
        clip,
        guard=ids.item(guard) if guard is not None else "",
    )


def _sent(request: Request, body: bytes, kind: str, headers: dict[str, str]) -> Response:
    """Send piece by piece, so that a slow reader keeps the reply here, where it is counted."""
    space = held(len(body))

    async def pieces() -> AsyncIterator[bytes]:
        for at in range(0, len(body) if space else 0, CHUNK):
            yield body[at : at + CHUNK]

    return StreamingResponse(pieces(), 200, {**headers, "content-length": str(len(body))}, kind)


async def show_spectrum(request: Request) -> JSONResponse:
    """Describe the stored spectrum of a recording: its levels, scale and tiles."""
    _only(request)
    return JSONResponse(await _signals(request).spectrum(ids.recording(request.path_params["uid"])))


async def show_tile(request: Request) -> Response:
    """Give one tile of the stored spectrum, one byte for each value. The header "signal" says what it is."""
    _only(request)
    place = [request.path_params[name] for name in ("level", "plane", "row", "column")]
    tile = await _signals(request).tile(ids.recording(request.path_params["uid"]), *place)
    about = json.dumps(tile.about)
    digest = hashlib.sha256(about.encode())
    digest.update(tile.data)
    etag = f'"{digest.hexdigest()}"'
    headers = {"etag": etag, "cache-control": "private, no-cache"}
    tags = request.headers.get("if-none-match", "").split(",")
    if any(tag.strip().removeprefix("W/") in ("*", etag) for tag in tags):
        return Response(status_code=304, headers=headers)
    return Response(tile.data, 200, {**headers, "signal": about}, "application/octet-stream")


async def show_clips(request: Request) -> JSONResponse:
    """List the raw clips of a place, the best first, or say why there is none."""
    _only(request, *_PLACE)
    return JSONResponse(await _signals(request).clips(_where(request)))


async def redraw(request: Request) -> Response:
    """Draw a spectrum from a raw clip. Where there is none, give the stored one and the reason."""
    drawn = ("low", "high", "size", "overlap", "window", "average", "level_low", "level_high")
    _only(request, *_PLACE, *drawn)
    given = {
        "low_hz": _number(request, "low"),
        "high_hz": _number(request, "high"),
        "size": _count(request, "size"),
        "overlap": _number(request, "overlap"),
        "window": request.query_params.get("window"),
        "average": _count(request, "average"),
        "level_low": _number(request, "level_low"),
        "level_high": _number(request, "level_high"),
    }
    view = View(**{name: value for name, value in given.items() if value is not None})  # ty: ignore[invalid-argument-type]
    body = await _signals(request).redraw(_where(request), view)
    return _sent(request, body, "application/json", {})


async def measure(request: Request) -> Response:
    """Draw a waterfall and frequency trace for an uninterrupted raw range."""
    _only(request, *_PLACE, "low", "high")
    view = View(low_hz=_number(request, "low"), high_hz=_number(request, "high"))
    body = await _signals(request).measure(_where(request), view)
    return _sent(request, body, "application/json", {})


async def trace(request: Request) -> Response:
    """Give strength, frequency and phase over time, all from the same clip."""
    _only(request, *_PLACE, "width", "points")
    points = _count(request, "points") or min(1024, MOST_POINTS)
    body = await _signals(request).trace(_where(request), _number(request, "width"), points)
    return _sent(request, body, "application/json", {})


def _named(name: str) -> dict[str, str]:
    return {"content-disposition": f'attachment; filename="{name}"'}


async def cut(request: Request) -> Response:
    """Download the chosen time and channel as a plain tar of two SigMF files."""
    _only(request, *_PLACE, "low", "high")
    where = _where(request)
    low, high = _count(request, "low", 0), _count(request, "high")
    if low is None or high is None or not low <= where.freq_hz <= high or low >= high:
        raise Problem(
            "bad_range", "Give a channel from low to high in Hz containing the frequency."
        )
    body = await _signals(request).cut(where, low, high)
    return _sent(request, body, "application/x-tar", _named("cut.tar"))


async def data(request: Request) -> Response:
    """Download the samples of a clip as a SigMF data file."""
    _only(request, *_PLACE)
    signals = _signals(request)
    one = await signals.describe(_where(request))
    kind = "application/octet-stream"
    selected = _selection(request, 4 * one.clip.stored, f'"{one.id}"', kind)
    if isinstance(selected, Response):
        if request.method == "HEAD":
            selected.headers.update(_named(f"airsweeper-{one.id}.sigmf-data"))
        return selected
    start, end, status, headers = selected
    found = await signals.stream(one, start, end)
    return _Stream(found.body, found.space, status, {**headers, **_named(found.name)}, kind)


async def meta(request: Request) -> Response:
    """Download the SigMF metadata of a clip, with the owner's notes in a field of their own."""
    _only(request, *_PLACE)
    name, body = await _signals(request).meta(_where(request))
    return _sent(request, body, "application/json", _named(name))


routes = [
    Route("/recordings/{uid}/cut.tar", cut),
    Route("/recordings/{uid}/spectrum", show_spectrum),
    Route("/recordings/{uid}/spectrum/{level:int}/{plane}/{row:int}/{column:int}", show_tile),
    *(
        Route(f"{place}/{name}", work)
        for place in ("/recordings/{uid}", "/items/{key}")
        for name, work in (
            ("clips", show_clips),
            ("redraw", redraw),
            ("measure", measure),
            ("trace", trace),
            ("clip.sigmf-data", data),
            ("clip.sigmf-meta", meta),
        )
    ),
]
