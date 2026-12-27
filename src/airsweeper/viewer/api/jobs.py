"""Watch background jobs and stop them."""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer import jobs
from airsweeper.viewer.api.changes import tables


async def newest(request: Request) -> JSONResponse:
    """List the newest jobs."""
    async with tables(request.app.state.db.read()) as conn:
        return JSONResponse({"jobs": await jobs.newest(conn)})


async def show(request: Request) -> JSONResponse:
    """Show the state and progress of one job."""
    async with tables(request.app.state.db.read()) as conn:
        return JSONResponse(await jobs.show(conn, request.path_params["id"]))


async def cancel(request: Request) -> JSONResponse:
    """Stop a job before its next step. What it has done stays."""
    async with tables(request.app.state.db.edit()) as conn:
        return JSONResponse(await jobs.cancel(conn, request.path_params["id"]))


routes = [
    Route("/jobs", newest),
    Route("/jobs/{id:uuid}", show),
    Route("/jobs/{id:uuid}/cancel", cancel, methods=["POST"]),
]
