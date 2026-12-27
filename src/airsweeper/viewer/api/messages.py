"""Message rows: the Search list with a message preview and a separate payload state."""

from typing import Any

from psycopg import AsyncConnection
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer.api.changes import tables
from airsweeper.viewer.api.items import _all, _Item, _texts
from airsweeper.viewer.api.search import _filter, _limit, _there
from airsweeper.viewer.names import title
from airsweeper.viewer.query import Filter, search

_PREVIEW = 300
_DMR = ("dmr", "dmr-data")


async def _previews(conn: AsyncConnection, rows: list[dict[str, Any]], group: str) -> None:
    """Add only the parts this list shows, using the item panel's disclosure policy for text."""
    for row in rows:
        row["title"] = row["title"] or title(row["type"])
        row["text"] = None  # the Search snippet is not the item panel's content decision
    if not rows or group == "batches":
        return
    values = {"keys": [r["key"] for r in rows], "recordings": [r["recording"] for r in rows]}
    found = await _all(
        conn,
        """SELECT e.event_key AS key,r.uid AS recording,r.path,e.kind::text AS kind,
            e.fields,e.encrypted,d.text,NULL AS mp3
        FROM unnest(%(keys)s::text[],%(recordings)s::uuid[]) w(key,recording)
        JOIN recording r ON r.uid=w.recording JOIN event e ON e.recording_id=r.id
            AND e.uid=left(w.key,32)::uuid AND e.event_key=w.key
        LEFT JOIN document d ON d.event_id=e.id AND d.part='message'""",
        values,
    )
    details = {(one["key"], one["recording"].hex): one for one in found}
    for row in rows:
        one = details[(row["key"], row["recording"])]
        item = _Item(
            one, {"texts": [{"part": "message", "text": one["text"]}] if one["text"] else []}
        )
        text = next(_texts(item), {})
        payload = item.value("payload_state") if row["type"] in _DMR else None
        if row["encrypted"] or payload == "encrypted":
            row.update(text_state="hidden", payload_state="encrypted")
        elif payload == "incomplete":
            row.update(text_state="absent", payload_state=payload)
        else:
            visible = (text.get("text") or "").strip()
            row.update(
                text=visible[:_PREVIEW] or None,
                text_state="hidden" if text.get("hidden") else "available" if visible else "absent",
                payload_state="complete" if payload == "complete" else None,
            )


async def show(request: Request) -> JSONResponse:
    """List message previews, address-only pages or batch checks with the Search filter and cursor.

    Use the returned filter and marker with /search/count. Payload state describes what the
    handset reader assembled, separately from the event's check (which can be for a header).
    """
    given, read = _filter(request.query_params)
    group = given.message_group or "messages"
    if given.message_group is None:
        given = given.join(Filter(message_group=group))
    limit = _limit(request)
    async with tables(request.app.state.db.read()) as conn:
        await _there(conn)
        found = await search.page(conn, given, request.query_params.get("after"), limit)
        await _previews(conn, found["items"], group)
    return JSONResponse(
        {
            "read": read,
            "filter": given.json(),
            "titles": {v: title(v) for v in given.types},
            **found,
        }
    )


routes = [Route("/messages", show)]
