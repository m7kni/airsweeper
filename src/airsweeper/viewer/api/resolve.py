"""Read saved item links together, without fetching the content of any item."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from psycopg import AsyncConnection
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer import ids, refresh
from airsweeper.viewer.api.changes import body, tables
from airsweeper.viewer.edits import store
from airsweeper.viewer.errors import Problem

_LIMIT = 200
_CHOICES = 20
_Link = tuple[str, UUID]


def _links(asked: dict[str, Any]) -> list[_Link]:
    items = asked.get("items")
    if set(asked) != {"items"} or not isinstance(items, list) or not 1 <= len(items) <= _LIMIT:
        raise Problem("bad_items", f"Give a list of 1 to {_LIMIT} saved items.")
    links = []
    for item in items:
        if (
            not isinstance(item, dict)
            or set(item) != {"key", "recording"}
            or not all(isinstance(value, str) for value in item.values())
        ):
            raise Problem("bad_item", "Give the key and recording of each item.")
        links.append((ids.item(item["key"]), ids.recording(item["recording"])))
    return links


# As in items.place, prefer a direct match in the named recording, then the newest
# kept link for that pair. Only then consider the same key in other recordings.
_HISTORY = f"""UNION ALL
    SELECT DISTINCT k.n,e.event_key,r.uid,false FROM (
        SELECT DISTINCT ON (w.n,h.key) w.n,h.item FROM missing w
        JOIN viewer.known_key h ON h.recording=w.recording AND
            (h.key=w.key OR (length(w.key)=32 AND left(h.key,32)=w.key))
        ORDER BY w.n,h.key,h.link IS NOT NULL,h.link DESC) k
    JOIN viewer.item i ON i.id=k.item JOIN recording r ON r.uid=i.recording
    JOIN {store.KEYED_EVENT.format(w="i")}"""


async def _resolve(conn: AsyncConnection, links: list[_Link]) -> dict[_Link, dict[str, Any]]:
    if not await store.copy_there(conn):
        raise Problem("no_copy", "The search copy is not there now.", 503, retry=True)
    history = await refresh.existing(conn, "viewer.known_key", "viewer.item")
    # Calls, messages, frames and signals share the same event table. Take one
    # snapshot and return at most one extra place per link to detect truncation.
    rows = await conn.execute(
        f"""WITH wanted AS (
            SELECT * FROM unnest(%s::text[],%s::uuid[]) WITH ORDINALITY w(key,recording,n)
        ), direct AS (
            SELECT w.n,e.event_key,r.uid,true AS present FROM wanted w
            JOIN recording r ON r.uid=w.recording
            CROSS JOIN LATERAL (SELECT event_key FROM event
                WHERE recording_id=r.id AND uid=left(w.key,32)::uuid
                    AND (length(w.key)=32 OR event_key=w.key) OFFSET 0) e
        ), missing AS (
            SELECT * FROM wanted WHERE n NOT IN (SELECT n FROM direct)
        ), known AS (
            SELECT * FROM direct
            {_HISTORY if len(history) == 2 else ""}
        ), matches AS (
            SELECT * FROM known UNION ALL
            SELECT w.n,e.event_key,r.uid,false FROM missing w
            CROSS JOIN LATERAL (SELECT recording_id,event_key FROM event WHERE uid=left(w.key,32)::uuid
                AND (length(w.key)=32 OR event_key=w.key) OFFSET 0) e
            JOIN recording r ON r.id=e.recording_id WHERE w.n NOT IN (SELECT n FROM known)
        ), choices AS (
            SELECT *,row_number() OVER (PARTITION BY n ORDER BY uid,event_key) AS pos FROM matches
        ) SELECT n,event_key,uid,present FROM choices WHERE pos<=%s ORDER BY n,pos""",
        ([key for key, _ in links], [uid for _, uid in links], _CHOICES + 1),
    )
    places: dict[_Link, list[dict[str, str]]] = {link: [] for link in links}
    current = set()
    async for n, key, uid, present in rows:
        link = links[n - 1]
        places[link].append({"key": key, "recording": uid.hex})
        if present:
            current.add(link)
    answers: dict[_Link, dict[str, Any]] = {}
    for link, found in places.items():
        if not found:
            answers[link] = {"status": "gone"}
        elif len(found) == 1:
            answers[link] = {"status": "current" if link in current else "moved", **found[0]}
        else:
            answers[link] = {
                "status": "ambiguous",
                "candidates": found[:_CHOICES],
                "more": len(found) > _CHOICES,
            }
    return answers


async def resolve(request: Request) -> JSONResponse:
    """Check saved links in request order, including repeats. This does not change any items."""
    links = _links(await body(request))
    async with tables(request.app.state.db.read()) as conn:
        answers = await _resolve(conn, list(dict.fromkeys(links)))
    return JSONResponse({"items": [answers[link] for link in links]})


routes = [Route("/items/resolve", resolve, methods=["POST"])]
