"""Write items to a file, watch it and fetch it. Cancel it with /jobs/ID/cancel."""

from __future__ import annotations

import asyncio

from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from airsweeper.viewer import export
from airsweeper.viewer.api.changes import _uuid, body, tables
from airsweeper.viewer.edits.store import copy_there
from airsweeper.viewer.errors import Problem

_CHECK_SECONDS = 60  # the check of a very long list, before its file is sent


async def make(request: Request) -> JSONResponse:
    """Start an export. Give "format", csv or json, and a frozen list as "selection" or "items".

    Each of "items" has its whole key and its recording. The file has one row for each item.
    """
    asked = await body(request)
    if unknown := asked.keys() - {"format", "selection", "items"}:
        raise Problem("bad_export", f"An export has no part called {', '.join(sorted(unknown))}.")
    if ("selection" in asked) == ("items" in asked):
        raise Problem("bad_export", "Give either a selection or items.")
    # The write check has compared it with the host that was asked, which is an allowed one.
    base = request.headers["origin"].rstrip("/")
    async with tables(request.app.state.db.edit()) as conn:
        if not await copy_there(conn):
            raise Problem("no_copy", "The search copy is not there now.", 503, retry=True)
        if "items" in asked:
            selection = await export.fix(conn, asked["items"])
        else:
            selection = _uuid(asked["selection"])
        settings = request.app.state.settings
        number = await export.start(conn, settings, asked.get("format"), selection, base)
        return JSONResponse(await export.show(conn, number), 202)


async def show(request: Request) -> JSONResponse:
    """Show how far an export is. "file" is its address once it is whole."""
    async with tables(request.app.state.db.read()) as conn:
        return JSONResponse(await export.show(conn, request.path_params["id"]))


async def file(request: Request) -> Response:
    """Download a finished export."""
    async with tables(request.app.state.db.read(_CHECK_SECONDS)) as conn:
        found = await export.ready(conn, request.path_params["id"])
    settings = request.app.state.settings

    def size() -> int:
        return path.lstat().st_size

    path = await asyncio.to_thread(
        export.path, settings, request.path_params["id"], found["format"]
    )
    try:
        whole = await asyncio.to_thread(size) == found["bytes"]
    except OSError:
        raise Problem("no_file", "The file of this export is no longer there.", 410) from None
    if not whole:
        raise Problem("file_changed", "The file of this export was changed.", 409)
    return FileResponse(
        path,
        media_type=export.FORMATS[found["format"]],
        filename=found["name"],
        headers={"cache-control": "no-store"},
    )


routes = [
    Route("/exports", make, methods=["POST"]),
    Route("/exports/{id:uuid}", show),
    Route("/exports/{id:uuid}/file", file),
]
