"""An ordered list is one guarded edit. Reading it never changes an item or guesses a link."""

from __future__ import annotations

import asyncio
import io
import json
import zipfile
from typing import Any
from uuid import uuid4

from psycopg import AsyncConnection
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from airsweeper.viewer import content, files, ids, refresh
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
            FROM viewer.edit WHERE kind='collection' AND source='hand'
            ORDER BY lower(value->>'name'),subject LIMIT %s""",
            (50 if request.query_params.get("short") == "1" else None,),
        )
        books = [
            {"id": key, "name": name, "count": n, "unverified": pending}
            async for key, name, n, pending in rows
        ]
    return JSONResponse(
        {"collections": books, "writable": bool(request.app.state.settings.edit_dsn)}
    )


async def _guides(conn: AsyncConnection, entries: set[str]) -> dict[str, Record]:
    """Resolve known and locally heard types together, just as the catalogue does."""
    from airsweeper.viewer.api import catalogue

    if not any(key.startswith("type:") for key in entries):
        return {}
    _, types = await catalogue._types(conn)
    return {one["id"]: one for one in types if one["id"] in entries}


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
    entries.difference_update(await _guides(conn, entries))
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
        f"""SELECT w.key,w.recording,e.t,e.freq_hz,p.name,e.kind,
        coalesce(c.mp3<>'' AND p.name=ANY(%s) AND NOT {content.ENCRYPTED},false) AS audio FROM
        unnest(%s::text[],%s::uuid[]) w(key,recording)
        JOIN recording r ON r.uid=w.recording
        JOIN {store.KEYED_EVENT.format(w="w")}
        LEFT JOIN protocol p ON p.id=e.protocol_id LEFT JOIN call c ON c.event_id=e.id""",
        (sorted(files.AUDIBLE), [key for key, _ in places], [uid for _, uid in places]),
    )
    return {
        (key, uid): {"name": title(protocol), "kind": kind, "t": stamp(t), "hz": hz, "audio": audio}
        async for key, uid, t, hz, protocol, kind, audio in rows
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
        guides = await _guides(conn, {i["entry"] for i in items if "entry" in i})
        if guides:
            notes = await conn.execute(
                """SELECT subject,value FROM viewer.edit WHERE kind='catalogue'
                AND source='hand' AND subject=ANY(%s)""",
                (list(guides),),
            )
            async for key, note in notes:
                guides[key]["personal"] = note
            cards.update(guides)
        await check_links(conn, list(cards.values()))
        records = [cards.get(i["entry"]) if "entry" in i else labels.get(pair(i)) for i in items]
    return {**book, "id": subject, "records": records, "present": [r is not None for r in records]}


async def show(request: Request) -> JSONResponse:
    """Read the ordered evidence, including originals with no matching search item."""
    return JSONResponse(
        {**await _read(request), "writable": bool(request.app.state.settings.edit_dsn)}
    )


def _markdown(book: Record) -> str:
    # Indent free text as literal code. A note cannot create a link, HTML or a remote image.
    def literal(text: str) -> str:
        return "\n".join("    " + line for line in text.splitlines())

    lines = ["# Private collection", literal(book["name"])]
    for i, (item, row) in enumerate(zip(book["items"], book["records"], strict=True), 1):
        verdict = {True: "Verified", False: "Unverified", None: "No verdict"}[item["verified"]]
        lines.append(f"## {i}. {verdict}")
        label = "Item no longer available"
        if row:
            label = (row.get("personal") or {}).get("name") or row["name"]
            if "key" in item:
                label += f" · {row['t']} · {row['hz']} Hz"
        ref = item["entry"] if "entry" in item else f"{item['recording']} / {item['key']}"
        lines.extend([literal(label), literal(ref), literal(item["evidence"])])
    return "\n\n".join(lines) + "\n"


def _archive(book: Record) -> bytes:
    target = io.BytesIO()
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("collection.md", _markdown(book))
        bundle.writestr("collection.json", json.dumps(book, ensure_ascii=False, indent=2))
    return target.getvalue()


async def export(request: Request) -> Response:
    """Download private evidence and references, never raw messages or recordings."""
    form = request.query_params.get("format", "json")
    if form not in ("json", "md", "zip"):
        raise Problem("bad_format", "Choose JSON, Markdown or ZIP.")
    book = await _read(request)
    headers = {
        "Content-Disposition": f'attachment; filename="collection.{form}"',
        "Cache-Control": "private, no-store",
    }
    if form == "md":
        return Response(_markdown(book), media_type="text/markdown", headers=headers)
    if form == "zip":
        return Response(
            await asyncio.to_thread(_archive, book), media_type="application/zip", headers=headers
        )
    return JSONResponse(book, headers=headers)


routes = [
    Route("/collections", index),
    Route("/collections", write, methods=["POST"]),
    Route("/collections/{id:uuid}", show),
    Route("/collections/{id:uuid}", write, methods=["POST", "DELETE"]),
    Route("/collections/{id:uuid}/export", export),
]
