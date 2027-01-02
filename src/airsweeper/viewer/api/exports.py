"""Write items to a file, watch it and fetch it. Cancel it with /jobs/ID/cancel."""

from __future__ import annotations

import asyncio
from typing import Any

from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from airsweeper.viewer import export
from airsweeper.viewer.api import packets as packet_list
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


_PACKET_KEYS = frozenset(
    """sort type check tag q id snr_min symbol_rate tolerance variant address path receiver
    payload_checked freq encrypted protection from to""".split()  # noqa: SIM905 - easier to read
)


async def freeze_packets(request: Request) -> JSONResponse:
    """Write down every packet that matches these packet filters, for an export."""
    asked = await body(request)
    unknown = {key for key in asked if key not in _PACKET_KEYS and not key.startswith("field.")}
    if unknown:
        raise Problem("bad_filter", f"Packets have no filter called {', '.join(sorted(unknown))}.")
    query = packet_list._read_query(asked)
    scope = query.scope()
    async with tables(request.app.state.db.edit()) as conn:
        if not await copy_there(conn):
            raise Problem("no_copy", "The search copy is not there now.", 503, retry=True)
        where, values, _types = await packet_list._prepare(conn, query)
        keys: list[str] = []
        recs: list[str] = []
        after = None
        while True:
            found = await packet_list._page(
                conn,
                after,
                query.sort,
                1000,
                where,  # ty: ignore[invalid-argument-type]  SQL from the packet filter builder
                values,
                scope,
            )
            for raw in found.items:
                row = packet_list._packet(raw)
                if packet_list._matching(row, query.filters, query.tolerance):
                    keys.append(row["key"])
                    recs.append(row["recording"])
                    if len(keys) > export.MOST_ITEMS:
                        raise Problem(
                            "too_many",
                            f"This list has more than {export.MOST_ITEMS:,} packets. Choose more filters.",
                            409,
                        )
            after = found.after
            if not after:
                break
        made = await (
            await conn.execute(
                """WITH made AS (INSERT INTO viewer.selection(items) VALUES(%s) RETURNING id),
                put AS (INSERT INTO viewer.selection_item(selection,place,key,recording)
                    SELECT made.id,w.n,w.key,w.recording::uuid
                    FROM made,unnest(%s::text[],%s::text[]) WITH ORDINALITY w(key,recording,n))
                SELECT id FROM made""",
                (len(keys), keys, recs),
            )
        ).fetchone()
        assert made
    return JSONResponse({"selection": str(made[0]), "items": len(keys)})


async def show(request: Request) -> JSONResponse:
    """Show how far an export is. "file" is its address once it is whole."""
    async with tables(request.app.state.db.read()) as conn:
        return JSONResponse(await export.show(conn, request.path_params["id"]))


async def _ready(request: Request) -> dict[str, Any]:
    """What a download needs, or the reason why it may not start."""
    async with tables(request.app.state.db.read(_CHECK_SECONDS)) as conn:
        return await export.ready(conn, request.app.state.settings, request.path_params["id"])


async def check(request: Request) -> JSONResponse:
    """Say whether a download may start now. A page can show the reason if it may not."""
    return JSONResponse(await _ready(request))


async def file(request: Request) -> Response:
    """Download a finished export. This makes the same check itself, just before it starts."""
    found = await _ready(request)
    settings, number = request.app.state.settings, request.path_params["id"]
    path = await asyncio.to_thread(export.path, settings, number, found["format"])
    return FileResponse(
        path,
        media_type=export.FORMATS[found["format"]],
        filename=found["name"],
        headers={"cache-control": "no-store"},
    )


routes = [
    Route("/exports", make, methods=["POST"]),
    Route("/exports/packets", freeze_packets, methods=["POST"]),
    Route("/exports/{id:uuid}", show),
    Route("/exports/{id:uuid}/check", check),
    Route("/exports/{id:uuid}/file", file),
]
