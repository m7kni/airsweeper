"""Automatic rules, with an exact preview required for every save."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer import rules
from airsweeper.viewer.api.changes import _uuid, body, tables
from airsweeper.viewer.api.edits import _pair, _saved_input
from airsweeper.viewer.api.search import _filter
from airsweeper.viewer.edits import store
from airsweeper.viewer.errors import Problem


async def index(request: Request) -> JSONResponse:
    """List rules and the version of each."""
    async with tables(request.app.state.db.read()) as conn:
        found = await rules.saved(conn)
    return JSONResponse({"rules": found, "writable": bool(request.app.state.settings.edit_dsn)})


def _draft(asked: dict[str, Any], old: rules.Rule | None, source: str) -> rules.Rule:
    saved = _saved_input(asked | {"filters": asked.get("filters", {})})
    tag = asked.get("tag")
    if not isinstance(tag, str) or not tag.strip() or len(tag) > 120:
        raise Problem("bad_tag", "Give a tag of up to 120 characters.")
    if not isinstance(asked.get("enabled"), bool):
        raise Problem("bad_rule", "Say whether this rule is on or off.")
    question = asked.get("search")
    if not isinstance(question, dict) or question.keys() - {"q", "mode", "zone", "filter"}:
        raise Problem("bad_filter", "Give a search for this rule.")
    given, _ = _filter(question)
    # Adding a tag must never invalidate a match on a later pass of the rules.
    if any(
        node.exclude_tags
        or "tag" in node.exclude_has
        or any(word.place in ("", "tag") for word in node.exclude_words)
        for node in given.nodes()
    ):
        raise Problem("bad_filter", "Automatic rules cannot exclude tags or unqualified words.")
    version = old["version"] if old else 0
    if asked.get("version", 0) != version:
        raise Problem("stale_preview", "The rule changed. Reopen it and preview again.", 409)
    rule = {
        "id": source,
        "version": version,
        "name": saved["name"],
        "tag": tag.strip(),
        "enabled": asked["enabled"],
        "filters": saved["filters"],
        "filter": given.json(),
        "zone": question.get("zone", "Europe/London"),
    }
    if rule != old:
        rule["version"] += 1
    return rule


async def _run(request: Request, *, save: bool) -> JSONResponse:
    asked = await body(request)
    source = str(_uuid(asked["id"]) if "id" in asked else uuid4())
    token = asked.get("token", "")
    after = asked.get("after", "")
    if not isinstance(token, str) or not isinstance(after, str) or ((save or after) and not token):
        raise rules.stale()
    db = request.app.state.db
    async with tables(db.edit(60) if save else db.read(60)) as conn:
        if save:
            await rules.hold(conn)
        old = next((one for one in await rules.saved(conn) if one["id"] == source), None)
        if old is None and "id" in asked:
            # A removed rule still owns its history and exclusions. Never
            # recycle its identifier for a new draft, even after an undo.
            history = await conn.execute(
                "SELECT 1 FROM viewer.change WHERE kind='rule' AND subject=%s LIMIT 1", (source,)
            )
            if await history.fetchone():
                raise rules.stale()
        rule = _draft(asked, old, source)
        reply = await rules.evaluate(conn, rule, old, save=save, token=token, after=after)
    return JSONResponse(reply)


async def preview(request: Request) -> JSONResponse:
    """Show exact counts and public items. Send the token and last key plus recording to continue."""
    return await _run(request, save=False)


async def save(request: Request) -> JSONResponse:
    """Apply a preview if its conditions, version and entire result still agree."""
    return await _run(request, save=True)


async def remove(request: Request) -> JSONResponse:
    """Remove only the disabled definition. Its history and exclusions stay intact."""
    source = str(request.path_params["id"])
    version = (await body(request)).get("version")
    async with tables(request.app.state.db.edit()) as conn:
        await store.lock(conn)
        old = next((one for one in await rules.saved(conn) if one["id"] == source), None)
        if not old or type(version) is not int or old["version"] != version:
            raise rules.stale()
        if old["enabled"]:
            raise Problem("active_rule", "Turn off this rule before removing it.", 409)
        seq, change = await store.new_set(
            conn, {"kind": "rule", "name": old["name"], "version": version, "removed": True}, "hand"
        )
        if await store.write(conn, seq, store.Edit("rule", None, source), {None: old}):
            raise rules.stale()
    return JSONResponse({"change": str(change)})


async def exclude(request: Request) -> JSONResponse:
    """Remove this rule's tag from one item and keep it off."""
    asked = await body(request)
    async with tables(request.app.state.db.edit()) as conn:
        change = await rules.veto(
            conn,
            str(request.path_params["id"]),
            str(_uuid(asked.get("tag"))),
            _pair(asked.get("item")),
            asked.get("version", 0),
        )
    return JSONResponse({"change": str(change)})


routes = [
    Route("/rules", index),
    Route("/rules/preview", preview, methods=["POST"]),
    Route("/rules/save", save, methods=["POST"]),
    Route("/rules/{id:uuid}", remove, methods=["DELETE"]),
    Route("/rules/{id:uuid}/exclude", exclude, methods=["POST"]),
]
