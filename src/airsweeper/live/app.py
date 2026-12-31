"""The live service over HTTP. Only the viewer talks to it, never a browser."""

from __future__ import annotations

import asyncio
import json
import os
import struct
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import aclosing, asynccontextmanager
from typing import Any

import numpy as np
import uvicorn
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from airsweeper import diagnostics
from airsweeper.config import Config
from airsweeper.live.metrics import Metrics
from airsweeper.live.records import shown
from airsweeper.live.service import COMMAND, CaptureInterrupted, Refused, Service
from airsweeper.reductions import GAIN_ERROR, configured
from airsweeper.storage import Folder
from airsweeper.web.app import Guard, _same_machine

CALLER = "x-airsweeper-viewer"
BODY = 4096


def _refusal(code: str, message: str, status: int) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message, "retry": False}}, status)


class ViewerOnly:
    """Refuses browsers. A page cannot send this header to another server without asking, and nobody says yes."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and CALLER not in Request(scope).headers:
            reply = _refusal(
                "viewer_only", "Use the viewer. This address is not for browsers.", 403
            )
            await reply(scope, receive, send)
            return
        await self.app(scope, receive, send)


async def _body(request: Request, *allowed: str) -> dict[str, Any]:
    raw = b""
    async for piece in request.stream():
        raw += piece
        if len(raw) > BODY:
            raise Refused("too_large", "That is too much.", 413)
    try:
        found = json.loads(raw or b"{}")
    except ValueError as error:
        raise Refused("not_json", "Send JSON.", 400) from error
    if not isinstance(found, dict) or set(found) - set(allowed):
        raise Refused("unknown_field", f"Send only: {', '.join(allowed) or 'nothing'}.", 400)
    return found


def _number(body: dict[str, Any], name: str, low: float, high: float) -> float | None:
    value = body.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float) or not low <= value <= high:
        raise Refused("bad_value", f"{name} must be a number from {low:g} to {high:g}.", 400)
    return value


def _service(request: Request) -> Service:
    return request.app.state.service


async def status(request: Request) -> JSONResponse:
    service = _service(request)
    return JSONResponse(
        {
            "radios": [station.status() for station in service.stations.values()],
            "recordings": [shown(one) for one in service.records.newest(20)],
            "warning_s": service.config.live.warning_s,
            "longest_s": service.config.live.longest_s,
        }
    )


async def tune(request: Request) -> JSONResponse:
    station = _service(request).station(request.path_params["radio"])
    body = await _body(
        request, "hz", "mode", "gain", "rfgr", "ifgr", "width_hz", "slot", "squelch_dbfs", "remove"
    )
    slot = body.get("slot")
    if slot is not None and (type(slot) is not int or slot not in (0, 1)):
        raise Refused("bad_value", "Choose slot 0 or 1.", 400)
    if "remove" in body:
        if slot != 1 or body["remove"] is not True or len(body) != 2:
            raise Refused("bad_value", "Only VFO 2 can be removed.", 400)
        return JSONResponse(await station.remove_second())
    threshold = _number(body, "squelch_dbfs", -160, 0)
    if threshold is not None and slot is None:
        raise Refused("bad_value", "Choose a slot for squelch.", 400)
    hz = _number(body, "hz", 1, 1e11)
    if hz is None or not isinstance(body.get("mode"), str):
        raise Refused("bad_value", "Give hz and mode.", 400)
    stages = {name: body[name] for name in ("rfgr", "ifgr") if name in body}
    if station.radio.driver == "sdrplay":
        if body.get("gain") not in (None, "auto"):
            raise Refused("bad_value", GAIN_ERROR, 400)
        gain = None
        try:
            configured(stages, agc=bool(station.radio.agc))
        except ValueError as error:
            raise Refused("bad_value", str(error), 400) from error
    else:
        if stages:
            raise Refused("bad_value", "rfgr and ifgr require SDRplay.", 400)
        gain = _number(body, "gain", -200, 200)
    width = _number(body, "width_hz", 500, 200000 if body["mode"] == "wfm" else 20000)
    return JSONResponse(
        await station.tune(
            round(hz),
            body["mode"],
            gain,
            width_hz=round(width) if width else None,
            slot=slot,
            squelch_dbfs=threshold if threshold is not None else -160,
            **stages,
        )
    )


async def release(request: Request) -> JSONResponse:
    station = _service(request).station(request.path_params["radio"])
    await _body(request)
    await station.release()
    return JSONResponse(station.status())


async def record(request: Request) -> JSONResponse:
    service = _service(request)
    station = service.station(request.path_params["radio"])
    longest = service.config.live.longest_s
    seconds = _number(await _body(request, "seconds"), "seconds", 1, longest)
    one = await station.record(float(seconds or longest))
    return JSONResponse(
        {"recording": shown(one), "next_planned": station.status()["next_planned"]}, 201
    )


async def _with_processing(service: Service, name: str) -> dict[str, Any]:
    one = service.find(name)
    return {
        "recording": shown(one)
        | {"processing": await asyncio.to_thread(service.records.processing, one)}
    }


async def recording(request: Request) -> JSONResponse:
    return JSONResponse(await _with_processing(_service(request), request.path_params["id"]))


async def stop(request: Request) -> JSONResponse:
    service = _service(request)
    await _body(request)
    one = await service.stop(request.path_params["id"])
    return JSONResponse(await _with_processing(service, one.id))


class _EventsResponse(StreamingResponse):
    def __init__(self, lines: AsyncGenerator[bytes], media_type: str = "text/event-stream") -> None:
        super().__init__(lines, media_type=media_type)
        self._lines = lines

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # A failed or cancelled send leaves the generator suspended at its yield.
        async with aclosing(self._lines):
            await super().__call__(scope, receive, send)


async def events(request: Request) -> Response:
    """Status, spectrum and warnings, for as long as somebody reads them."""
    station = _service(request).station(request.path_params["radio"])

    async def lines() -> AsyncGenerator[bytes]:
        with station.events() as feed:
            yield _event("status", station.status())
            while True:
                message = await feed.get()
                yield _event(message.kind, message.head)

    return _EventsResponse(lines())


def _event(kind: str, head: dict[str, Any]) -> bytes:
    return f"event: {kind}\ndata: {json.dumps(head)}\n\n".encode()


async def waterfall(request: Request) -> Response:
    """Length-prefixed binary rows. A slow reader only gets the latest spectrum."""
    if not _same_machine(request):
        raise Refused("local_only", "Use local streaming on this machine.", 403)
    station = _service(request).station(request.path_params["radio"])

    async def rows() -> AsyncGenerator[bytes]:
        with station.events() as feed:
            while True:
                message = await feed.get()
                if message.kind == "released":
                    return
                if message.kind == "spectrum":
                    yield struct.pack("<I", len(message.data)) + message.data

    return _EventsResponse(rows(), media_type="application/octet-stream")


def _mono(pcm: bytes) -> bytes:
    pairs = np.frombuffer(pcm, "<i2").reshape(-1, 2)
    return (pairs.sum(axis=1, dtype=np.int32) // 2).astype("<i2").tobytes()


async def audio(request: Request) -> Response:
    """Length-prefixed s16le PCM, with interleaved stereo only by request."""
    if not _same_machine(request):
        raise Refused("local_only", "Use local streaming on this machine.", 403)
    station = _service(request).station(request.path_params["radio"])
    if not station.facts:
        raise Refused("not_tuned", "Tune the radio first.")

    stereo = request.query_params.get("stereo") == "1"

    async def packets() -> AsyncGenerator[bytes]:
        with station.hearing("sound", "second") as queue:
            while message := await queue.get():
                slot, pcm = message.head["slot"], message.data
                if message.head.get("channels") == 2:
                    if stereo:
                        # High bit marks interleaved left/right; low bit remains the slot.
                        slot |= 0x80
                    else:
                        pcm = _mono(pcm)
                head = struct.pack("<BI", slot, message.head["rate_hz"])
                for start in range(0, len(pcm), 3200):
                    packet = head + pcm[start : start + 3200]
                    yield struct.pack("<I", len(packet)) + packet

    return _EventsResponse(packets(), media_type="application/octet-stream")


def _wav(rate: int) -> bytes:
    """A header for sound without an end."""
    form = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, 1, rate, 2 * rate, 2, 16)
    return b"RIFF\xff\xff\xff\xffWAVE" + form + b"data\xff\xff\xff\xff"


async def sound(request: Request) -> Response:
    station = _service(request).station(request.path_params["radio"])
    if not station.facts:
        raise Refused("not_tuned", "Tune the radio first.")
    rate = station.facts["sound_hz"]

    async def pieces() -> AsyncIterator[bytes]:
        with station.hearing("sound") as queue:
            yield _wav(rate)
            while message := await queue.get():
                if message.head["rate_hz"] != rate:
                    return  # An open WAV cannot change rate on a retune.
                yield _mono(message.data) if message.head.get("channels") == 2 else message.data

    return StreamingResponse(pieces(), media_type="audio/wav")


async def _refused(request: Request, error: Exception) -> JSONResponse:
    assert isinstance(error, Refused)
    if metrics := _service(request).metrics:
        metrics.refused(
            request.path_params.get("radio"),
            error.code,
            request.scope["endpoint"] is record and not isinstance(error, CaptureInterrupted),
        )
    return _refusal(error.code, str(error), error.status)


async def _http(_: Request, error: Exception) -> JSONResponse:
    assert isinstance(error, HTTPException)
    return _refusal("refused", "There is nothing like that here.", error.status_code)


def create_app(
    folder: Folder,
    config: Config,
    command: tuple[str, ...] = COMMAND,
    ready: Callable[[Service], None] | None = None,
) -> ASGIApp:
    process = diagnostics.token()
    signals = None
    if process:
        from airsweeper.telemetry import request_signals

        signals = request_signals("airsweeper.live")

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncGenerator[None]:
        metrics = Metrics(signals[1], config) if signals else None
        service = app.state.service = Service(folder, config, command, metrics=metrics)
        await service.start()
        if ready:
            ready(service)
        try:
            yield
        finally:
            await service.end()

    radio = "/v1/radios/{radio}"
    routes = [
        Route("/v1/status", status),
        Route(f"{radio}/events", events),
        Route(f"{radio}/waterfall", waterfall),
        Route(f"{radio}/audio", audio),
        Route(f"{radio}/sound", sound),
        Route(f"{radio}/tune", tune, methods=["POST"]),
        Route(f"{radio}/release", release, methods=["POST"]),
        Route(f"{radio}/record", record, methods=["POST"]),
        Route("/v1/recordings/{id}", recording),
        Route("/v1/recordings/{id}/stop", stop, methods=["POST"]),
    ]
    application: ASGIApp = Starlette(
        routes=routes,
        exception_handlers={Refused: _refused, HTTPException: _http},
        lifespan=lifespan,
    )
    if signals and process:
        from airsweeper.live.requests import LiveRequests

        application = LiveRequests(application, routes, process, signals, {events, sound})
    return Guard(ViewerOnly(application), config.live.hosts)


def serve(
    folder: Folder, config: Config, command: tuple[str, ...] = COMMAND, *, fd: int | None = None
) -> None:
    from airsweeper.live.service import check

    check(config)
    listen = os.environ.get("AIRSWEEPER_LISTEN") or config.live.listen
    print(f"the live service listens on port {config.live.port}", flush=True)
    uvicorn.run(
        create_app(folder, config, command),
        host=listen,
        port=config.live.port,
        fd=fd,
        http="h11",  # the viewer speaks HTTP/1.0, which this server answers without chunks
        ws="none",  # sockets terminate at the viewer
        proxy_headers=False,  # local streams require the actual loopback peer
        log_level="warning",
        access_log=False,
        server_header=False,
        timeout_graceful_shutdown=2,
    )
