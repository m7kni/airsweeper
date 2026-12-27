"""An ordered list is one guarded edit. Reading it never changes an item or guesses a link."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from psycopg import AsyncConnection
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer import ids, refresh
from airsweeper.viewer.api.changes import body, tables
from airsweeper.viewer.edits import store
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.names import title
from airsweeper.viewer.paging import stamp

type Record = dict[str, Any]


def require(ok: bool) -> None:
    if not ok:
        raise Problem(
            "bad_entry", "Choose distinct, available items and check the name and evidence."
        )


def text(value: Any, limit: int) -> str:
    require(isinstance(value, str) and len(value) <= limit and "\0" not in value)
    return value.strip()


def pair(item: Record) -> store.Place:
    key, recording = item.get("key", ""), item.get("recording", "")
    require(isinstance(key, str) and len(key) == 64 and isinstance(recording, str))
    return ids.item(key), ids.recording(recording)


async def current(conn: AsyncConnection, kind: str, subject: str) -> Record | None:
    row = await (
        await conn.execute(
            "SELECT value FROM viewer.edit WHERE kind=%s AND subject=%s AND source='hand' AND item IS NULL",
            (kind, subject),
        )
    ).fetchone()
    return row[0] if row else None


async def save(
    conn: AsyncConnection,
    kind: str,
    subject: str,
    value: Record | None,
    old: Record | None,
    revision: Any,
) -> JSONResponse:
    """Compare the revision under the edit lock, without posting private evidence twice."""
    if (old and old["revision"]) != revision:
        raise Problem("stale", "Someone changed this. Refresh before saving again.", 409)
    if value is not None:
        value["revision"] = str(uuid4())
    change = await store.save(conn, store.Edit(kind, value, subject), [None], old)
    return JSONResponse({"id": subject, "change": await store.details(conn, change)})


async def index(request: Request) -> JSONResponse:
    """List collections and how many items still need verification."""
    async with tables(request.app.state.db.read()) as conn:
        if not await refresh.existing(conn, "viewer.catalogue_entry"):
            return JSONResponse({"collections": [], "writable": False})
        rows = await conn.execute(
            """SELECT subject,value->>'name',jsonb_array_length(value->'items'),
            jsonb_array_length(jsonb_path_query_array(value, '$.items[*] ? (@.verified == false)'))
            FROM viewer.edit WHERE kind='collection' AND source='hand' ORDER BY lower(value->>'name'),subject"""
        )
        books = [
            {"id": key, "name": name, "count": n, "unverified": pending}
            async for key, name, n, pending in rows
        ]
    return JSONResponse(
        {"collections": books, "writable": bool(request.app.state.settings.edit_dsn)}
    )


async def _items(conn: AsyncConnection, given: Any, old: Record | None) -> None:
    require(isinstance(given, list) and len(given) <= 500)
    places: set[store.Place] = set()
    entries: set[str] = set()
    for one in given:
        require(isinstance(one, dict) and {"evidence", "verified"} <= one.keys())
        require(one["verified"] is None or isinstance(one["verified"], bool))
        one["evidence"] = text(one["evidence"], 8000)
        if "entry" in one:
            require(
                one.keys() == {"entry", "evidence", "verified"} and isinstance(one["entry"], str)
            )
            entries.add(one["entry"])
        else:
            require(one.keys() == {"key", "recording", "evidence", "verified"})
            places.add(pair(one))
    require(len(places) + len(entries) == len(given))
    # A missing original can stay while the owner edits the rest of the list.
    for item in old["items"] if old else []:
        if "entry" in item:
            entries.discard(item["entry"])
        else:
            places.discard(pair(item))
    if entries:
        rows = await conn.execute(
            "SELECT id::text FROM viewer.catalogue_entry WHERE id::text=ANY(%s)", (list(entries),)
        )
        require(entries == {key async for (key,) in rows})
    require(places == await store._there(conn, places))


async def write(request: Request) -> JSONResponse:
    """Create or replace a collection, keeping the order supplied. Updates need its revision."""
    asked = await body(request)
    public = request.path_params.get("id")
    subject = str(public or uuid4())
    async with tables(request.app.state.db.edit()) as conn:
        await store.lock(conn)
        old = await current(conn, "collection", subject)
        if public and not old:
            raise Problem("no_collection", "This collection is no longer here.", 404)
        revision = asked.pop("revision", None)
        if request.method == "DELETE":
            require(not asked)
            value = None
        else:
            require(asked.keys() == {"name", "items"})
            name = text(asked["name"], 120)
            require(bool(name))
            await _items(conn, asked["items"], old)
            value = {"name": name, "items": asked["items"]}
        return await save(conn, "collection", subject, value, old, revision)


async def _labels(conn: AsyncConnection, items: list[Record]) -> dict[store.Place, Record]:
    places = [pair(one) for one in items if "key" in one]
    if not places or not await store.copy_there(conn):
        return {}
    rows = await conn.execute(
        """SELECT w.key,w.recording,e.t,e.freq_hz,p.name,e.kind FROM
        unnest(%s::text[],%s::uuid[]) w(key,recording)
        JOIN recording r ON r.uid=w.recording
        JOIN event e ON e.recording_id=r.id AND e.uid=left(w.key,32)::uuid AND e.event_key=w.key
        LEFT JOIN protocol p ON p.id=e.protocol_id""",
        ([key for key, _ in places], [uid for _, uid in places]),
    )
    return {
        (key, uid): {"name": title(protocol), "kind": kind, "t": stamp(t), "hz": hz}
        async for key, uid, t, hz, protocol, kind in rows
    }


async def check_links(conn: AsyncConnection, records: list[Record]) -> None:
    """Keep a withdrawn match for the owner to review. Never follow a nearby replacement."""
    chosen = [
        (row, number, pair(link))
        for row in records
        if row.get("personal")
        for number, link in row["personal"]["links"].items()
    ]
    present = await store._there(conn, {place for _, _, place in chosen})
    for row, number, place in chosen:
        if place not in present:
            row.setdefault("missing", []).append(number)


async def _read(request: Request) -> Record:
    subject = str(request.path_params["id"])
    async with tables(request.app.state.db.read()) as conn:
        book = await current(conn, "collection", subject)
        if not book:
            raise Problem("no_collection", "This collection is no longer here.", 404)
        items = book["items"]
        labels = await _labels(conn, items)
        rows = await conn.execute(
            """SELECT c.id::text,c.source,c.slug,c.detail,e.value FROM viewer.catalogue_entry c
            LEFT JOIN viewer.edit e ON e.kind='catalogue' AND e.subject=c.id::text AND e.source='hand'
            WHERE c.id::text=ANY(%s)""",
            ([i["entry"] for i in items if "entry" in i],),
        )
        cards = {
            key: {**detail, "id": key, "source": source, "slug": slug, "personal": personal}
            async for key, source, slug, detail, personal in rows
        }
        await check_links(conn, list(cards.values()))
        records = [cards.get(i["entry"]) if "entry" in i else labels.get(pair(i)) for i in items]
    return {**book, "id": subject, "records": records, "present": [r is not None for r in records]}


async def show(request: Request) -> JSONResponse:
    """Read the ordered evidence, including originals with no matching search item."""
    return JSONResponse(
        {**await _read(request), "writable": bool(request.app.state.settings.edit_dsn)}
    )


async def export(request: Request) -> JSONResponse:
    """Download the ordered evidence and media references as private JSON."""
    return JSONResponse(
        await _read(request),
        headers={"Content-Disposition": 'attachment; filename="collection.json"'},
    )


routes = [
    Route("/collections", index),
    Route("/collections", write, methods=["POST"]),
    Route("/collections/{id:uuid}", show),
    Route("/collections/{id:uuid}", write, methods=["POST", "DELETE"]),
    Route("/collections/{id:uuid}/export", export),
]
