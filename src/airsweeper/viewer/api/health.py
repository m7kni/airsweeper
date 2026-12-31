"""Is the process alive, can it answer, and what does it depend on?"""

from __future__ import annotations

from datetime import UTC, datetime

import psycopg
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer.errors import Problem
from airsweeper.viewer.media import catalogue
from airsweeper.viewer.paging import stamp


async def healthz(_: Request) -> JSONResponse:
    """Say that the process is alive, without using the database."""
    return JSONResponse({"status": "ok"})


def upgrade_problem(request: Request) -> Problem | None:
    """Keep the request gate and readiness probe in agreement."""
    upgrade = request.app.state.upgrade
    if upgrade is not None:
        if not upgrade.done():
            return Problem("upgrading", "Checking the database layout.", 503, retry=True)
        if not upgrade.result():
            return Problem("upgrade_failed", "Check the database upgrade log and restart.", 503)
    return None


async def readyz(request: Request) -> JSONResponse:
    """Say whether the search database can be used. Files and live radio do not count."""
    if problem := upgrade_problem(request):
        raise problem
    await request.app.state.db.check()
    return JSONResponse({"status": "ready"})


async def health(request: Request) -> JSONResponse:
    """Report the state of each part and when it was checked."""
    try:
        await request.app.state.db.check()
        state = "ready"
    except Problem, psycopg.Error:
        state = "unavailable"
    database = {"state": state, "checked": stamp(datetime.now(UTC))}
    folders = await request.app.state.files.states()
    clips = await catalogue.health(request.app.state.db)
    return JSONResponse({"database": database, "files": folders, "clips": clips})


routes = [Route("/health", health)]
