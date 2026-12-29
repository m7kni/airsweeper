"""Make a change, read the history, undo and redo."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection, errors
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from airsweeper.viewer.edits import boundaries, bulk, items, store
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


async def make(request: Request) -> Response:
    """Change a tag, favourite, note, name or correction.

    "value" null removes it. "was" is the value the page showed before a note, name or correction
    was edited. Give "items" (key and recording), or "selection" for a frozen list. A tag is given
    by "tag", its name (up to 120 characters when adding). A name or correction has its identity
    or field in "subject".
    With a selection and no "was", each item must still have the value it had in the list.
    """
    return await _write(request, None)


async def _write(request: Request, action: store.Action | None) -> Response:
    keys = request.headers.getlist("Idempotency-Key")
    public = request.path_params.get("id")
    asked = await body(request) if action is None or (keys and await request.body()) else {}
    receipt = None
    if keys:
        if len(keys) != 1 or not re.fullmatch(r"[A-Za-z0-9._~-]{1,128}", keys[0]):
            raise Problem(
                "bad_idempotency_key", "Send one Idempotency-Key of 1 to 128 URL-safe characters."
            )
        # Bind undo-latest to the operation, not the change it would pick on a retry.
        content = json.dumps([action, str(public), asked], sort_keys=True, separators=(",", ":"))
        receipt = store.Receipt(keys[0], hashlib.sha256(content.encode()).digest())
    elif action is None:
        _validate(asked)
    async with tables(request.app.state.db.edit()) as conn:
        if receipt:
            previous = await receipt.previous(conn)
            if previous:
                status, reply = previous
                return Response(reply, status, media_type="application/json")
            if action is None:
                _validate(asked)
        result = await _make(conn, asked) if action is None else await _turn(conn, public, action)
        if receipt:
            await receipt.save(conn, result.status_code, bytes(result.body))
        return result


def _validate(asked: dict[str, Any]) -> None:
    kind = asked.get("kind")
    if kind in ("rule", "veto"):
        raise Problem("bad_kind", "Change automatic tags through Automatic rules.")
    if kind == "saved_search":
        raise Problem("bad_kind", "Use the saved searches address to change a saved search.")
    if kind in ("catalogue", "collection"):
        raise Problem("bad_kind", "Use Catalogue or Collections to change these entries.")
    if kind == "bookmark":
        raise Problem("bad_kind", "Use the bookmarks address to save a measurement.")
    if "value" not in asked:
        raise Problem("bad_value", "Say what the new value is. Use null to remove it.")
    # Older clients could save longer tags. Keep those removable.
    if kind == "tag" and asked["value"] is not None:
        tag = asked.get("tag")
        if isinstance(tag, str) and len(tag) > 120:
            raise Problem("bad_subject", "Give a tag of up to 120 characters.")


async def _make(conn: AsyncConnection, asked: dict[str, Any]) -> JSONResponse:
    # Before the tag is made, so that two writers cannot block each other.
    await store.lock(conn)
    kind = asked.get("kind")
    subject = await store.tag(conn, asked.get("tag")) if kind == "tag" else asked.get("subject")
    if not isinstance(kind, str) or not isinstance(subject, str | None):
        raise Problem("bad_kind", "There is no such kind of change.")
    edit = store.Edit(kind, asked["value"], subject or "")
    if kind == "boundary":
        given = asked.get("items")
        if "selection" in asked or not isinstance(given, list) or len(given) != 1:
            raise Problem("bad_boundary", "Choose one call, not a selection.")
        targets = await _items(conn, edit, asked)
        change = await boundaries.save(conn, edit, targets, asked)
        return JSONResponse(await store.details(conn, change))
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


async def _turn(conn: AsyncConnection, public: UUID | None, action: store.Action) -> JSONResponse:
    if public is None:
        public = await store.latest_undoable(conn)
        if public is None:
            return JSONResponse({"id": None})
    job = await bulk.turn(conn, public, action)
    if job:
        return JSONResponse({"id": str(public), "job": str(job)}, 202)
    # "changes" holds only the items that could not be turned. A fresh request retries them.
    shown = await store.details(conn, public, held=True)
    return JSONResponse(shown | {"retry": shown["counts"]["held"] > 0})


async def undo(request: Request) -> Response:
    """Undo a change where nothing later stands in the way. Ask again to retry the rest."""
    return await _write(request, "undo")


async def undo_latest(request: Request) -> Response:
    """Undo the latest hand change in force, or return no identifier when there is none."""
    return await _write(request, "undo")


async def redo(request: Request) -> Response:
    """Make a change again on the items where it was undone."""
    return await _write(request, "redo")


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
