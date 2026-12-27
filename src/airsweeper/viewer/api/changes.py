"""Make a change, read the history, undo and redo."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection, errors
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer.edits import bulk, items, store
from airsweeper.viewer.errors import Problem

_MOST = 200  # items named one by one in a request; more need a frozen list


@asynccontextmanager
async def tables(source: Any) -> AsyncGenerator[AsyncConnection]:
    """Open a connection, and say so plainly when the edit tables are not there."""
    try:
        async with source as conn:
            yield conn
    except (errors.UndefinedTable, errors.InvalidSchemaName) as error:
        message = "The viewer's own tables are missing. Run airsweeper viewer migrate."
        raise Problem("not_migrated", message, 503) from error
    except errors.DataError as error:
        raise Problem("bad_value", "The database cannot store this value.") from error


async def body(request: Request) -> dict[str, Any]:
    try:
        value = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise Problem("not_json", "A change must be sent as JSON.") from error
    if not isinstance(value, dict):
        raise Problem("not_json", "A change must be a JSON object.")
    return value


def _uuid(value: Any) -> UUID:
    try:
        return UUID(str(value))
    except ValueError as error:
        raise Problem("bad_id", "This is not an identifier of the viewer.") from error


def _number(request: Request, name: str, default: int, most: int) -> int:
    text = request.query_params.get(name, str(default))
    if not (text.isascii() and text.isdigit() and len(text) < 10):
        raise Problem("bad_number", f"{name} must be a whole number.")
    return min(int(text), most)


async def make(request: Request) -> JSONResponse:
    """Change a tag, favourite, note, name or correction.

    "value" null removes it. "was" is the value the page showed before a note, name or correction
    was edited. Give "items" (key and recording), or "selection" for a frozen list. A tag is given
    by "tag", its name. A name or correction has its identity or field in "subject".
    With a selection and no "was", each item must still have the value it had in the list.
    """
    asked = await body(request)
    kind = asked.get("kind")
    if kind in ("rule", "veto"):
        raise Problem("bad_kind", "Change automatic tags through Automatic rules.")
    if kind == "saved_search":
        raise Problem("bad_kind", "Use the saved searches address to change a saved search.")
    if kind == "bookmark":
        raise Problem("bad_kind", "Use the bookmarks address to save a measurement.")
    if "value" not in asked:
        raise Problem("bad_value", "Say what the new value is. Use null to remove it.")
    async with tables(request.app.state.db.edit()) as conn:
        # Before the tag is made, so that two writers cannot block each other.
        await store.lock(conn)
        subject = await store.tag(conn, asked.get("tag")) if kind == "tag" else asked.get("subject")
        if not isinstance(kind, str) or not isinstance(subject, str | None):
            raise Problem("bad_kind", "There is no such kind of change.")
        edit = store.Edit(kind, asked["value"], subject or "")
        if "selection" in asked:
            was = {"was": asked["was"]} if "was" in asked else None
            change, job, replaces = await bulk.start(conn, edit, _uuid(asked["selection"]), was)
            reply = {"id": str(change), "job": str(job), "replaces": replaces}
            return JSONResponse(reply, 202)
        change = await store.save(conn, edit, await _items(conn, edit, asked), asked.get("was"))
        return JSONResponse(await store.details(conn, change))


async def _items(conn: AsyncConnection, edit: store.Edit, asked: dict[str, Any]) -> list[Any]:
    if not store.KINDS[edit.kind].on_item:
        return [None]
    given = asked.get("items")
    if not isinstance(given, list) or not 0 < len(given) <= _MOST:
        raise Problem("bad_items", f"Give from 1 to {_MOST} items, or a selection.")
    wanted = []
    for one in given:
        if not isinstance(one, dict) or not all(isinstance(part, str) for part in one.values()):
            raise Problem("bad_items", "An item has a key and a recording.")
        wanted.append(await items.named(conn, one.get("key", ""), one.get("recording", "")))
    known = await items.locate(conn, list(dict.fromkeys(wanted)))
    if not known.keys() >= set(wanted):
        raise Problem("no_item", store.GONE, 404, retry=True)
    return list(dict.fromkeys(known.values()))


async def history(request: Request) -> JSONResponse:
    """List changes, newest first. Give "after" back for the next page."""
    after = request.query_params.get("after")
    async with tables(request.app.state.db.read()) as conn:
        found, more = await store.history(
            conn, _uuid(after) if after else None, _number(request, "limit", 100, 500) or 1
        )
    return JSONResponse({"changes": found, "after": str(more) if more else None})


async def details(request: Request) -> JSONResponse:
    """Show one change with each item before and after. "held" shows what an undo left."""
    async with tables(request.app.state.db.read()) as conn:
        return JSONResponse(
            await store.details(
                conn,
                request.path_params["id"],
                held="held" in request.query_params,
                skip=_number(request, "skip", 0, 999_999_999),
                failure_skip=_number(request, "failure_skip", 0, 999_999_999),
                limit=_number(request, "limit", 100, 500),
            )
        )


async def _turn(request: Request, action: store.Action) -> JSONResponse:
    public = request.path_params.get("id")
    async with tables(request.app.state.db.edit()) as conn:
        if public is None:
            public = await store.latest_undoable(conn)
            if public is None:
                return JSONResponse({"id": None})
        job = await bulk.turn(conn, public, action)
        if job:
            return JSONResponse({"id": str(public), "job": str(job)}, 202)
        # "changes" holds only the items that could not be turned. The same request tries them again.
        shown = await store.details(conn, public, held=True)
        return JSONResponse(shown | {"retry": shown["counts"]["held"] > 0})


async def undo(request: Request) -> JSONResponse:
    """Undo a change where nothing later stands in the way. Ask again to retry the rest."""
    return await _turn(request, "undo")


async def undo_latest(request: Request) -> JSONResponse:
    """Undo the latest hand change in force, or return no identifier when there is none."""
    return await _turn(request, "undo")


async def redo(request: Request) -> JSONResponse:
    """Make a change again on the items where it was undone."""
    return await _turn(request, "redo")


async def retry(request: Request) -> JSONResponse:
    """Try a bulk change again on the items that it could not reach."""
    public = request.path_params["id"]
    async with tables(request.app.state.db.edit()) as conn:
        job = await bulk.retry(conn, public)
    return JSONResponse({"id": str(public), "job": str(job)}, 202)


routes = [
    Route("/changes", history),
    Route("/changes", make, methods=["POST"]),
    Route("/changes/undo", undo_latest, methods=["POST"]),
    Route("/changes/{id:uuid}", details),
    Route("/changes/{id:uuid}/undo", undo, methods=["POST"]),
    Route("/changes/{id:uuid}/redo", redo, methods=["POST"]),
    Route("/changes/{id:uuid}/retry", retry, methods=["POST"]),
]
