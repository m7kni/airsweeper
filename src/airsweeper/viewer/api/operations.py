"""Show local service status and control registered radios and viewer jobs."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from time import monotonic

from psycopg import errors
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.decoder_programs import inventory
from airsweeper.heartbeats import Capabilities, Heartbeat, Registration
from airsweeper.viewer import operations, redecode
from airsweeper.viewer.api.changes import body, tables
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.refresh import existing


async def fleet(request: Request) -> JSONResponse:
    """List radio assignments and the tuning last acknowledged by each agent."""
    radios = []
    async with tables(request.app.state.db.read()) as conn:
        if await existing(conn, "control.agent"):
            rows = await conn.execute("""SELECT slot,generation,sequence,received,low_hz,high_hz,
                rates,usable,mode,revision,applied,centre_hz,statement_timestamp()
                FROM control.agent ORDER BY slot""")
            async for (
                slot,
                generation,
                sequence,
                received,
                low,
                high,
                rates,
                usable,
                mode,
                revision,
                applied,
                centre,
                now,
            ) in rows:
                radio = Capabilities(low, high, tuple(rates), usable)
                state = Registration(Heartbeat(generation, sequence, (radio,)), received)
                radios.append(
                    {
                        "slot": slot,
                        "generation": generation,
                        "mode": mode,
                        "revision": revision,
                        "current": revision == applied,
                        "centre_hz": centre,
                        "low_hz": low,
                        "high_hz": high,
                        "rates": rates,
                        "usable": usable,
                        "health": state.health(now=now, timeout=timedelta(seconds=10)),
                    }
                )
    return JSONResponse({"radios": radios, "writable": bool(request.app.state.settings.edit_dsn)})


async def assign(request: Request) -> JSONResponse:
    """Change a radio assignment unless the registration or assignment has changed."""
    data = await body(request)
    if (
        set(data) != {"slot", "generation", "revision", "mode"}
        or data["mode"] not in ("pinned", "roving")
        or any(
            type(data[key]) is not int or not 0 < data[key] < 2**53
            for key in ("slot", "generation", "revision")
        )
    ):
        raise Problem("bad_assignment", "Choose a registered radio and a valid assignment.")
    try:
        async with tables(request.app.state.db.edit()) as conn:
            row = await (
                await conn.execute(
                    """UPDATE control.agent SET mode=%(mode)s,revision=revision+1
                WHERE slot=%(slot)s AND generation=%(generation)s AND revision=%(revision)s
                AND received BETWEEN clock_timestamp()-interval '10 seconds' AND clock_timestamp()
                RETURNING revision""",
                    data,
                )
            ).fetchone()
            if not row:
                raise Problem(
                    "stale_assignment",
                    "The radio changed or went offline. Refresh and try again.",
                    409,
                )
    except errors.InsufficientPrivilege as exc:
        raise Problem("read_only", "This viewer cannot assign radios.", 403) from exc
    return JSONResponse({"revision": row[0]})


async def queues(request: Request) -> JSONResponse:
    """Count jobs by state and list available viewer actions, paused jobs first."""
    settings = request.app.state.settings
    async with tables(request.app.state.db.read()) as conn:
        counts = await operations.queue_counts(conn)
        jobs = []
        if settings.edit_dsn and counts["viewer"] is not None:
            jobs = await operations.actionable(conn, clips=redecode.enabled(settings))
    return JSONResponse({"queues": counts, "jobs": jobs})


async def change(request: Request) -> JSONResponse:
    """Pause or resume a viewer job, or retry a failed local clip reading."""
    data = await body(request)
    action = data.get("action")
    version = data.get("version")
    if (
        set(data) != {"action", "version"}
        or action not in ("pause", "resume", "retry")
        or not isinstance(version, str)
        or not version.isascii()
        or not version.isdigit()
        or len(version) > 10
    ):
        raise Problem("bad_action", "Choose an action on a listed job.")
    if action == "retry" and not redecode.enabled(request.app.state.settings):
        raise Problem("disabled", "Reading clips again is not enabled.", 403)
    async with tables(request.app.state.db.edit()) as conn:
        await operations.change_job(conn, request.path_params["id"], action, version)
    return JSONResponse({"accepted": True})


def _decoder_report() -> dict:
    # Keep only the public installation facts. In particular, never send a local version receipt.
    fields = ("program", "readers", "source", "extra_state", "action")
    return {
        "programs": [
            {key: row[key] for key in fields} for row in inventory(extras_only=True)["programs"]
        ]
    }


class _DecoderReport:
    """Share one off-loop inspection per viewer, even when the last caller disconnects."""

    task: asyncio.Task[dict] | None = None
    expires = 0.0

    async def _load(self) -> dict:
        try:
            return await asyncio.to_thread(_decoder_report)
        finally:
            self.expires = monotonic() + 15

    async def get(self) -> dict:
        task = self.task
        if task is None or (task.done() and monotonic() >= self.expires):
            self.task = task = asyncio.create_task(self._load())
        return await asyncio.shield(task)


async def decoders(request: Request) -> JSONResponse:
    """Show extra decoder installation state on this viewer for the owner only."""
    if request.query_params:
        raise Problem("bad_parameters", "Decoder status takes no parameters.")
    state = request.app.state
    report = getattr(state, "decoder_report", None)
    if report is None:
        state.decoder_report = report = _DecoderReport()
    return JSONResponse(await report.get(), headers={"cache-control": "no-store"})


routes = [
    Route("/operations/decoders", decoders),
    Route("/operations/radios", fleet),
    Route("/operations/radios", assign, methods=["POST"]),
    Route("/operations/queues", queues),
    Route("/operations/jobs/{id:uuid}", change, methods=["POST"]),
]
