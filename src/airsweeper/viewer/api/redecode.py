"""Compare readings of one stored paging clip. The original item is read-only."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer import ids, jobs, redecode
from airsweeper.viewer.api.changes import body, tables
from airsweeper.viewer.api.signal import _only, _signals, _where
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.media.signal import Where
from airsweeper.viewer.names import title

_DISABLED = "Reading a clip again needs a local viewer with editing on."


def _place(request: Request, clip: str = "") -> Where:
    key = ids.item(request.path_params["key"])
    if len(key) != 64:
        raise Problem("short_key", "Give the whole item key.")
    recording = ids.recording(request.path_params["recording"])
    return Where(recording.hex, key, clip=clip, message_types=redecode.READERS)


async def history(request: Request) -> JSONResponse:
    """List recent attempts, checking clip permission again before returning any result."""
    where = _place(request)
    if not redecode.enabled(request.app.state.settings):
        return JSONResponse({"why": _DISABLED})
    choices, why = await redecode.available(_signals(request), where)
    if not choices:
        return JSONResponse({"why": why})
    async with tables(request.app.state.db.read()) as conn:
        rows = await conn.execute(
            """SELECT j.id,j.spec-'_control'-'_paused',c.answer FROM viewer.clip_run c
             JOIN viewer.job j ON c.job=j.id WHERE recording=%s AND item_key=%s
             AND j.spec->>'clip'=ANY(%s) ORDER BY c.made DESC LIMIT 10""",
            (ids.recording(where.recording), where.item, list(choices)),
        )
        runs = []
        for number, spec, answer in await rows.fetchall():
            if not choices[spec["clip"]].items() <= spec.items():
                continue
            shown = await jobs.show(conn, number)
            if answer and "type" in answer:
                answer["type"] = title(answer["type"])
            runs.append(
                shown | {"input": spec, "answer": answer if shown["state"] == "done" else None}
            )
        return JSONResponse(
            {"clips": list(choices), "formats": choices, "runs": runs},
            headers={"cache-control": "no-store"},
        )


def _settings(asked: dict[str, Any], audio: bool) -> None:
    keys = {"clip", "mode", "start_ms", "end_ms", "offset_hz"}
    if not audio:
        keys.add("decoder")
    if (
        set(asked) != keys
        or not isinstance(asked["clip"], str)
        or not re.fullmatch("[0-9a-f]{32}", asked["clip"])
        or any(type(asked[name]) is not int for name in ("start_ms", "end_ms", "offset_hz"))
        or not 0 <= asked["start_ms"] <= asked["end_ms"] - 100 <= redecode.MAX_MS - 100
        or abs(asked["offset_hz"]) > 3000
        or asked["mode"] not in (("AM", "FM") if audio else ("normal", "inverted"))
        or (not audio and asked["decoder"] not in redecode.READERS)
    ):
        raise Problem(
            "bad_settings",
            "Choose a reader and mode, at least 100 ms inside the clip and an offset within 3000 Hz.",
        )


async def _start(request: Request, *, audio: bool) -> JSONResponse:
    if not redecode.enabled(request.app.state.settings):
        raise Problem("disabled", _DISABLED, 403)
    asked = await body(request)
    _settings(asked, audio)
    where = _place(request, asked["clip"])
    signals = _signals(request)
    shape = await redecode.select(signals, where, asked)
    if audio:
        data = await redecode.samples(signals, where, shape)
        pcm = await asyncio.to_thread(redecode.listen, data, asked | shape)
        return JSONResponse(
            {"pcm": pcm, "rate": shape["rate_hz"], "mode": asked["mode"], "clip": where.clip},
            headers={"cache-control": "no-store"},
        )
    spec = asked | shape | {"recording": where.recording, "key": where.item}
    async with tables(request.app.state.db.edit()) as conn:
        number = await jobs.add(conn, redecode.KIND, spec, total=3)
        await conn.execute(
            "INSERT INTO viewer.clip_run(job,recording,item_key) VALUES (%s,%s,%s)",
            (number, ids.recording(where.recording), where.item),
        )
    return JSONResponse({"id": str(number)}, 202)


async def make(request: Request) -> JSONResponse:
    """Start a second decode of an authorised clip."""
    return await _start(request, audio=False)


async def listen(request: Request) -> JSONResponse:
    """Listen in another mode to the same checked clip and interval."""
    return await _start(request, audio=True)


async def read_range(request: Request) -> JSONResponse:
    """Run all local detectors on one checked selection without storing a reading."""
    if not redecode.enabled(request.app.state.settings):
        raise Problem("disabled", _DISABLED, 403)
    _only(request, "first", "samples", "frequency", "clip", "guard")
    where = _where(request)
    asked = await body(request)
    packet = asked.get("packet", "")
    if (
        not re.fullmatch("[0-9a-f]{32}", where.clip)
        or set(asked) - {"mode", "packet"}
        or asked.get("mode") not in ("normal", "inverted")
        or not isinstance(packet, str)
        or len(packet) > 4096
    ):
        raise Problem("bad_settings", "Choose a clip, polarity and optional packet format.")
    async with _signals(request).reader_cut(where) as (cut, rate, offset):
        result = await redecode.decode(
            cut, {**asked, "decoder": "all", "rate_hz": rate, "offset_hz": offset}
        )
    return JSONResponse(result)


_PATH = "/redecode/{recording}/{key}"
routes = [
    Route("/recordings/{uid}/read-clip", read_range, methods=["POST"]),
    Route(_PATH, history),
    Route(_PATH, make, methods=["POST"]),
    Route(_PATH + "/listen", listen, methods=["POST"]),
]
