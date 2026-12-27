"""Search: rows, counts, identities, arrivals and frozen lists for one filter.

Every address takes the same three: "q", what was typed; "filter", the JSON form that the buttons
and saved links use; and "mode", exact or fuzzy. "zone" is the time zone of the days in "q".
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer import fields
from airsweeper.viewer.api.changes import body, tables
from airsweeper.viewer.edits.store import copy_there
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.names import title
from airsweeper.viewer.query import Filter, parse, search
from airsweeper.viewer.query.parse import NAMES

_MOST = 200
_FREEZE_SECONDS = 60


def _filter(asked: Mapping[str, Any]) -> tuple[Filter, list[dict[str, Any]]]:
    for name in ("q", "zone", "mode"):
        if not isinstance(asked.get(name, ""), str):
            raise Problem("bad_filter", f"{name} must be text.")
    mode = asked.get("mode") or "exact"
    typed, read = parse(asked.get("q", ""), asked.get("zone") or "Europe/London", mode)
    if not asked.get("filter"):
        return typed, read
    given = Filter.read(asked["filter"])
    if "mode" not in asked and given.mode != typed.mode:
        typed, read = parse(asked.get("q", ""), asked.get("zone") or "Europe/London", given.mode)
    return typed.join(given), read


async def _there(conn: AsyncConnection) -> None:
    if not await copy_there(conn):
        raise Problem("no_copy", "The search copy is not there now.", 503, retry=True)


def _limit(request: Request) -> int:
    text = request.query_params.get("limit", "50")
    if not (text.isascii() and text.isdigit() and len(text) < 10 and int(text)):
        raise Problem("bad_number", "limit must be a whole number above 0.")
    return min(int(text), _MOST)


async def show(request: Request) -> JSONResponse:
    """Find items, newest first, and say how the text was read. Give "after" back to go on."""
    given, read = _filter(request.query_params)
    limit = _limit(request)
    numbers = [
        part["text"]
        for part in read
        if re.fullmatch(r"\d+", part["text"], re.ASCII) and "frequencies" in part["filter"]
    ]
    async with tables(request.app.state.db.read()) as conn:
        await _there(conn)
        found = await search.page(conn, given, request.query_params.get("after"), limit)
        same = await search.same_number(conn, numbers)
    for item in found["items"]:
        item["title"] = item["title"] or title(item["type"])
    titles = {name: title(name) for name in given.types}
    return JSONResponse(
        {"read": read, "filter": given.json(), "titles": titles, "also_identities": same, **found}
    )


async def show_count(request: Request) -> JSONResponse:
    """Count the items that match. With "routine", count the routine frames that are left out.

    With the "marker" of a page, the count is of the list which that page began.
    """
    given, _ = _filter(request.query_params)
    async with tables(request.app.state.db.read()) as conn:
        await _there(conn)
        after, listed = (request.query_params.get(name) for name in ("after", "marker"))
        routine = "routine" in request.query_params
        return JSONResponse(await search.count(conn, given, after, listed=listed, routine=routine))


async def show_identities(request: Request) -> JSONResponse:
    """List the identities that the search means, with their items by role and kind."""
    given, _ = _filter(request.query_params)
    async with tables(request.app.state.db.read()) as conn:
        await _there(conn)
        return JSONResponse(await search.identities(conn, given))


async def show_arrivals(request: Request) -> JSONResponse:
    """Count matching items that were loaded since a page. Give its "marker"."""
    given, _ = _filter(request.query_params)
    async with tables(request.app.state.db.read()) as conn:
        await _there(conn)
        return JSONResponse(
            await search.arrivals(conn, given, request.query_params.get("marker", ""))
        )


async def frozen(
    request: Request, work: Callable[..., Awaitable[tuple[UUID, int]]]
) -> JSONResponse:
    """Read the search in a request, and let "work" write down what it means."""
    asked = await body(request)
    if unknown := asked.keys() - {"q", "zone", "mode", "filter", "marker"}:
        raise Problem("bad_filter", f"A search has no part called {', '.join(sorted(unknown))}.")
    given, _ = _filter(asked)
    marker = asked.get("marker")
    if not isinstance(marker, str | None):
        raise Problem("bad_filter", "marker must be text.")
    async with tables(request.app.state.db.edit(_FREEZE_SECONDS)) as conn:
        await _there(conn)
        selection, items = await work(conn, given, marker)
    return JSONResponse({"selection": str(selection), "items": items, "filter": given.json()})


async def freeze(request: Request) -> JSONResponse:
    """Freeze the result into a fixed list, and say exactly how many items it has."""
    return await frozen(request, search.freeze)


async def show_fields(_: Request) -> JSONResponse:
    """List what can be filtered: the names for the box, and the decoder's own fields by type."""
    return JSONResponse({"names": NAMES, "types": fields.NAMED, "exact": sorted(fields.KNOWN)})


routes = [
    Route("/search", show),
    Route("/search/count", show_count),
    Route("/search/identities", show_identities),
    Route("/search/arrivals", show_arrivals),
    Route("/search/fields", show_fields),
    Route("/search/freeze", freeze, methods=["POST"]),
]
