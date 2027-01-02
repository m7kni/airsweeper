"""Read the owner's edits and saved searches, and review items that moved."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import UUID, uuid4

from psycopg.rows import dict_row
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer import ids, refresh
from airsweeper.viewer.api.changes import body, tables
from airsweeper.viewer.api.items import place
from airsweeper.viewer.edits import bulk, items, store
from airsweeper.viewer.edits.tags import manage
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.paging import stamp
from airsweeper.viewer.query import match


async def tags(request: Request) -> JSONResponse:
    """List tags by name, or give the palette a bounded names-only list."""
    names_only = request.query_params.get("names") == "1"
    async with (
        tables(request.app.state.db.read()) as conn,
        conn.cursor(row_factory=dict_row) as rows,
    ):
        if names_only:
            await rows.execute(
                "SELECT id::text AS id,name FROM viewer.tag ORDER BY lower(name),id LIMIT 50"
            )
        else:
            await rows.execute(
                """SELECT t.id::text AS id,t.name,count(DISTINCT d.item) AS items FROM viewer.tag t
                LEFT JOIN viewer.edit d ON d.kind='tag' AND d.subject=t.id::text
                GROUP BY t.id ORDER BY lower(t.name),t.id"""
            )
        return JSONResponse(
            {"tags": await rows.fetchall(), "writable": bool(request.app.state.settings.edit_dsn)}
        )


async def preview_tag(request: Request) -> JSONResponse:
    """Count affected items and saved references without changing them."""
    asked = await body(request)
    async with tables(request.app.state.db.read(25)) as conn:
        return JSONResponse(await manage(conn, request.path_params["id"], asked, save=False))


async def save_tag(request: Request) -> JSONResponse:
    """Apply a confirmed change only if the entire preview still holds."""
    asked = await body(request)
    async with tables(request.app.state.db.edit(60)) as conn:
        return JSONResponse(await manage(conn, request.path_params["id"], asked, save=True))


async def names(request: Request) -> JSONResponse:
    """List names with the public identities they describe.

    Channel spellings are returned under one canonical identity with the name readers show.
    """
    async with tables(request.app.state.db.read()) as conn:
        found = []
        for identity, name in (await match.names(conn)).items():
            try:
                who = ids.Identity.parse(identity)
            except Problem:
                continue  # records written before the API may not use public identities
            found.append(
                {
                    "id": str(who),
                    "scheme": who.scheme,
                    "network": who.network,
                    "value": who.value,
                    "name": name,
                }
            )
        found.sort(key=lambda one: (one["name"].lower(), one["id"]))
        return JSONResponse({"names": found})


async def for_item(request: Request) -> JSONResponse:
    """Get the manual note and star, and tags with their sources, on one item."""
    key = ids.item(request.path_params["key"])
    async with tables(request.app.state.db.read()) as conn:
        if not await refresh.existing(conn, "viewer.edit"):
            return JSONResponse({"available": False})
        if not await store.copy_there(conn):
            raise Problem("no_copy", "The search copy is not there now.", 503, retry=True)
        places, _ = await place(conn, key, request.query_params.get("recording", ""))
        if len(places) != 1:
            raise Problem("several", "This key is in two recordings. Say which one.", 409)
        [(key, recording)] = places
        where = (key, recording)
        async with conn.cursor(row_factory=dict_row) as cursor:
            await cursor.execute(
                """SELECT t.id::text AS id,t.name,bool_or(d.source='hand') AS manual,
                bool_or(d.source<>'hand') AS automatic,
                jsonb_agg(d.value || jsonb_build_object('id',d.source) ORDER BY d.source)
                    FILTER (WHERE d.source<>'hand') AS rules
                FROM viewer.item i JOIN viewer.edit d ON d.item=i.id AND d.kind='tag'
                JOIN viewer.tag t ON t.id::text=d.subject
                WHERE i.key=%s AND i.recording=%s GROUP BY t.id ORDER BY lower(t.name)""",
                where,
            )
            tagged = await cursor.fetchall()
        values = await conn.execute(
            """SELECT d.kind,d.value FROM viewer.edit d JOIN viewer.item i ON i.id=d.item
            WHERE i.key=%s AND i.recording=%s AND d.source='hand' AND d.kind IN ('note','favourite')""",
            where,
        )
        edits = {kind: value async for kind, value in values}
    return JSONResponse(
        {
            "available": True,
            "writable": bool(request.app.state.settings.edit_dsn),
            "tags": tagged,
            "note": edits.get("note"),
            "favourite": bool(edits.get("favourite")),
        }
    )


async def corrections(request: Request) -> JSONResponse:
    """List the items with corrections; the ordinary item reply shows their values."""
    async with tables(request.app.state.db.read()) as conn:
        rows = await conn.execute(
            """SELECT i.key,i.recording,i.kind,i.freq_hz,i.t,count(*) FROM viewer.item i
            JOIN viewer.edit d ON d.item=i.id AND d.kind='correction'
            WHERE i.state='linked' GROUP BY i.id ORDER BY i.t DESC,i.key,i.recording"""
        )
        return JSONResponse(
            {
                "items": [
                    {
                        "key": key,
                        "recording": rec.hex,
                        "kind": kind,
                        "freq_hz": hz,
                        "t": stamp(t),
                        "count": n,
                    }
                    async for key, rec, kind, hz, t, n in rows
                ]
            }
        )


def _pair(given: Any) -> tuple[str, UUID]:
    if not isinstance(given, Mapping) or not all(
        isinstance(given.get(name), str) for name in ("key", "recording")
    ):
        raise Problem("bad_item", "Give the public item key and recording.")
    return ids.item(given["key"]), ids.recording(given["recording"])


async def selection(request: Request) -> JSONResponse:
    """Freeze explicitly selected public items, or refuse if one is no longer there."""
    picked = (await body(request)).get("items")
    if not isinstance(picked, list) or not 0 < len(picked) <= 10_000:
        raise Problem("bad_items", "Select from 1 to 10,000 items.")
    wanted = list(dict.fromkeys(map(_pair, picked)))
    if any(len(key) != 64 for key, _ in wanted):
        raise Problem("bad_item", "Give the whole item key for a selection.")
    keys, recordings = zip(*wanted, strict=True)
    async with tables(request.app.state.db.edit(60)) as conn:
        if not await store.copy_there(conn):
            raise Problem("no_copy", "The search copy is not there now.", 503, retry=True)
        selected, total = await bulk.freeze(
            conn,
            """EXISTS(SELECT FROM unnest(%(keys)s::text[],%(recordings)s::uuid[]) w(key,recording)
            WHERE e.uid=left(w.key,32)::uuid AND e.event_key=w.key AND r.uid=w.recording)""",
            {"keys": list(keys), "recordings": list(recordings)},
        )
        if total != len(wanted):
            raise Problem(
                "selection_changed",
                "Some selected items are no longer there. Select them again.",
                409,
            )
    return JSONResponse({"selection": str(selected), "items": total})


async def review(request: Request) -> JSONResponse:
    """List doubtful links, without disclosing the values on missing items."""
    async with tables(request.app.state.db.read()) as conn:
        found = await items.look(conn)
    for one in found:
        one["edits"] = sorted({edit["kind"] for edit in one["edits"]})
    return JSONResponse({"items": found})


async def decide(request: Request) -> JSONResponse:
    """Keep edits on their old item or link them to a chosen public item and recording."""
    asked = await body(request)
    key, rec = _pair(asked.get("item"))
    action = asked.get("action")
    async with tables(request.app.state.db.edit()) as conn:
        if action == "keep":
            await items.keep(conn, key, rec)
        elif action == "link":
            new, within = _pair(asked.get("to"))
            await items.link(conn, key, rec, new, within.hex)
        else:
            raise Problem("bad_action", "Choose whether to link or keep the edits.")
    return JSONResponse({"item": {"key": key, "recording": rec.hex}, "action": action})


async def saved(request: Request) -> JSONResponse:
    """List saved searches, or read one by its permanent identifier."""
    async with tables(request.app.state.db.read()) as conn:
        public = request.path_params.get("id")
        rows = await conn.execute(
            """SELECT subject,value FROM viewer.edit WHERE kind='saved_search' AND source='hand'
            AND (%s::text IS NULL OR subject=%s) ORDER BY lower(value->>'name'),subject""",
            (str(public) if public else None, str(public) if public else None),
        )
        found = [value | {"id": subject} async for subject, value in rows]
    if public:
        if not found:
            raise Problem("no_saved_search", "This saved search is not there.", 404)
        return JSONResponse(found[0])
    return JSONResponse({"searches": found})


def _saved_name(name: Any) -> str:
    if not isinstance(name, str) or not name.strip() or len(name) > 120:
        raise Problem("bad_name", "Give the saved search a name of up to 120 characters.")
    return name.strip()


def _saved_input(asked: dict[str, Any]) -> dict[str, Any]:
    name = _saved_name(asked.get("name"))
    filters, sort = asked.get("filters"), asked.get("sort")
    reserved = {"item", "rec", "tab", "sort"}
    if (
        not isinstance(filters, dict)
        or reserved.intersection(filters)
        or not all(
            key and isinstance(values, list) and all(isinstance(value, str) for value in values)
            for key, values in filters.items()
        )
        or not isinstance(sort, str | None)
    ):
        raise Problem("bad_filter", "Give the filters and sort from the search address.")
    return {"name": name, "filters": filters, "sort": sort}


async def save_search(request: Request) -> JSONResponse:
    """Save the complete address of a search, using the usual change history."""
    value = _saved_input(await body(request))
    public = str(uuid4())
    async with tables(request.app.state.db.edit()) as conn:
        change = await store.save(conn, store.Edit("saved_search", value, public), [None])
        reply = await store.details(conn, change)
    return JSONResponse(reply | {"saved": {"id": public, **value}}, 201)


async def rename_search(request: Request) -> JSONResponse:
    """Rename an unchanged saved search without moving it to a new identifier."""
    public = str(request.path_params["id"])
    asked = await body(request)
    if asked.keys() != {"name", "previous"}:
        raise Problem("bad_rename", "Give the new name and the displayed saved search.")
    name = _saved_name(asked["name"])
    previous = asked["previous"]
    fields = {"name", "filters", "sort"}
    if not isinstance(previous, dict) or previous.keys() not in (fields, fields | {"id"}):
        raise Problem("bad_previous", "Give the displayed name, filters and sort in previous.")
    if "id" in previous and previous["id"] != public:
        raise Problem("bad_id", "The displayed saved search must match the address.")
    seen = _saved_input(previous) | {"name": previous["name"]}  # Compare it without trimming.
    async with tables(request.app.state.db.edit()) as conn:
        await store.lock(conn)
        rows = await conn.execute(
            """SELECT value FROM viewer.edit WHERE kind='saved_search' AND subject=%s
            AND source='hand' AND item IS NULL""",
            (public,),
        )
        row = await rows.fetchone()
        if row is None:
            raise Problem("no_saved_search", "This saved search is not there.", 404)
        (current,) = row
        # The usual writer accepts an already-applied value. Rename always checks the snapshot.
        if current != seen:
            raise Problem(
                "changed_meanwhile",
                "This saved search changed. Read it again before renaming.",
                409,
            )
        value = current | {"name": name}
        change = await store.save(conn, store.Edit("saved_search", value, public), [None], seen)
        reply = await store.details(conn, change)
    return JSONResponse(reply | {"saved": {"id": public, **value}})


async def remove_search(request: Request) -> JSONResponse:
    """Remove the saved search only if it is still as shown."""
    public = request.path_params["id"]
    value = _saved_input(await body(request))
    async with tables(request.app.state.db.edit()) as conn:
        change = await store.save(
            conn, store.Edit("saved_search", None, str(public)), [None], value
        )
        return JSONResponse(await store.details(conn, change))


routes = [
    Route("/edits/tags", tags),
    Route("/edits/tags/{id:uuid}/preview", preview_tag, methods=["POST"]),
    Route("/edits/tags/{id:uuid}/save", save_tag, methods=["POST"]),
    Route("/edits/names", names),
    Route("/edits/items/{key}", for_item),
    Route("/edits/corrections", corrections),
    Route("/edits/selection", selection, methods=["POST"]),
    Route("/edits/review", review),
    Route("/edits/review", decide, methods=["POST"]),
    Route("/edits/saved-searches", saved),
    Route("/edits/saved-searches", save_search, methods=["POST"]),
    Route("/edits/saved-searches/{id:uuid}", saved),
    Route("/edits/saved-searches/{id:uuid}", remove_search, methods=["DELETE"]),
    Route("/edits/saved-searches/{id:uuid}/rename", rename_search, methods=["POST"]),
]
