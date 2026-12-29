"""Control the registered radios through the viewer's normal edit boundary."""

from __future__ import annotations

from datetime import timedelta

from psycopg import errors
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.heartbeats import Capabilities, Heartbeat, Registration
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


routes = [Route("/operations/radios", fleet), Route("/operations/radios", assign, methods=["POST"])]
