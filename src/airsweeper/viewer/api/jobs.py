"""Watch background jobs and stop them."""

from __future__ import annotations

from datetime import UTC, datetime

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer import export, jobs, operations, redecode
from airsweeper.viewer.api.changes import tables
from airsweeper.viewer.refresh import existing


async def newest(request: Request) -> JSONResponse:
    """List the newest jobs, with an opt-in summary of controls and export links."""
    settings = request.app.state.settings
    details = request.query_params.get("controls") == "1"
    writable = bool(settings.edit_dsn)
    async with tables(request.app.state.db.read()) as conn:
        # Search-only copies can serve Operations without installing the viewer's job store.
        if details and not await existing(conn, "viewer.job"):
            return JSONResponse({"jobs": [], "available": False, "writable": False, "actions": []})
        rows = await jobs.newest(conn, include_cancel=details and writable)
        if not details:
            return JSONResponse({"jobs": rows})
        actions = (
            await operations.actionable(conn, clips=redecode.enabled(settings)) if writable else []
        )
    cutoff = datetime.now(UTC) - export.KEEP
    for row in rows:
        if (
            row["kind"] == export.KIND
            and row["state"] == "done"
            and row["finished"]
            and datetime.fromisoformat(row["finished"]) > cutoff
            and row["result"]
            and not row["result"].get("expired")
        ):
            row["file"] = f"/api/v1/exports/{row['id']}/file"
    return JSONResponse({"jobs": rows, "writable": writable, "actions": actions})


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
