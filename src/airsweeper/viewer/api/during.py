"""Opt-in literal conversation search and the checked messages next to the calls."""

from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from starlette.requests import Request

from airsweeper.viewer import content
from airsweeper.viewer.api.items import _Item
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.paging import stamp
from airsweeper.viewer.query import conversations, match
from airsweeper.viewer.query.filter import Filter

Row = dict[str, Any]
_LIMIT = 100
# Use the same span and slot rule as call visibility, but never take a passed
# header alone as permission to show or match a body. Only clear calls qualify.
_PARTS = f"""SELECT e.id,e.t,e.recording_id,e.freq_hz,e.event_key,r.uid AS recording,
        r.path,c.slot,coalesce(c.audio_seconds,e.seconds,0) AS duration,c.mp3,e.fields
    FROM event e JOIN recording r ON r.id=e.recording_id JOIN call c ON c.event_id=e.id
    WHERE e.kind='call' AND NOT {content.ENCRYPTED} AND """
_NOTES = f"""SELECT a.id AS turn,a.event_key,a.recording,a.t AS started,a.path,
        e.id,e.t,e.fields,p.name AS mode,d.text,'message' AS kind,NULL AS mp3
    FROM parts a JOIN event e ON e.recording_id=a.recording_id AND e.freq_hz=a.freq_hz
        AND e.t BETWEEN a.t AND a.t+a.duration*interval '1 second'
        AND (a.slot IS NULL OR coalesce(e.fields->>'slot',e.fields->'decoded'->>'slot',
            a.slot::text)=a.slot::text)
    JOIN document d ON d.event_id=e.id AND d.part='message'
    LEFT JOIN protocol p ON p.id=e.protocol_id
    WHERE e.kind='message' AND e.checked='passed' AND NOT coalesce({content.MARKED},false)"""
_SAID = """SELECT a.id,a.event_key,a.recording,a.t,a.path,a.id,a.t,a.fields,NULL,d.text,
        'transcript',a.mp3 FROM parts a JOIN document d ON d.event_id=a.id AND d.part='transcript'
    WHERE a.duration>%(short)s"""


def words(request: Request) -> str:
    """Read one literal instead of interpreting it as search operators."""
    value = request.query_params.get("during", "").strip()
    if not value or len(value) > 500 or "\0" in value:
        raise Problem("bad_filter", "Enter between 1 and 500 characters to find during calls.")
    return value


def _allowed(row: Row) -> bool:
    # Apply the item and message preview rules to the whole document before
    # counting a hit, even if the stored name falls outside the excerpt.
    item = _Item(row | {"encrypted": False}, {})
    return bool(row["text"].strip()) and not (
        item.hidden((), row["text"]) or item.value("payload_state") in ("encrypted", "incomplete")
    )


def _excerpt(row: Row, term: str) -> str:
    text = row["text"]
    at = row["pos"] - 1
    start, end = max(0, at - 40), at + len(term) + 40
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


async def search(conn: AsyncConnection, given: Filter, request: Request, limit: int) -> Row:
    """Return one visible hit per effective conversation, newest matching call first."""
    term = words(request)
    offset = request.query_params.get("offset", "0")
    if not offset.isascii() or not offset.isdigit() or len(offset) > 7:
        raise Problem("bad_number", "Use a whole number from 0 to 9999999 for offset.")
    skip = int(offset)
    compiled = await match.compile(conn, given)
    members = (await conversations.membership(conn)).relation
    query = f"""WITH parts AS NOT MATERIALIZED ({_PARTS}{compiled.where or "TRUE"}),
        hits AS ({_NOTES} UNION ALL {_SAID})
        SELECT h.*,m.conversation,strpos(lower(h.text),lower(%(term)s)) AS pos
        FROM hits h LEFT JOIN {members} m ON m.call=h.turn
        WHERE strpos(lower(h.text),lower(%(term)s))>0
        ORDER BY h.started DESC,h.turn,h.t,h.id"""
    params = compiled.params | {"term": term, "short": content.SHORT_PARAMS["_short_seconds"]}
    seen = set()
    items: list[Row] = []
    async with conn.cursor("during", row_factory=dict_row) as cursor:
        await cursor.execute(query.encode(), params)
        async for row in cursor:
            group = row["conversation"] or row["turn"]
            if group in seen or not _allowed(row):
                continue
            if len(items) == limit:
                return {"during": term, "items": items, "next": skip + limit}
            seen.add(group)
            if len(seen) > skip:
                items.append(
                    {
                        "key": row["event_key"],
                        "recording": row["recording"].hex,
                        "t": stamp(row["t"]),
                        "kind": row["kind"],
                        "text": _excerpt(row, term),
                    }
                )
    return {"during": term, "items": items, "next": None}


async def messages(
    conn: AsyncConnection, members: str, group: Row | None, selected: int, term: str
) -> Row:
    """Show the first 100 permitted messages of the group and any later hit on the selected call."""
    scope = (
        f"e.id IN (SELECT call FROM {members} WHERE conversation=%(group)s)"
        if group
        else "e.id=%(selected)s"
    )
    query = f"""WITH parts AS ({_PARTS}{scope}), notes AS ({_NOTES})
        SELECT DISTINCT ON (id) *,strpos(lower(text),lower(%(term)s)) AS pos
        FROM notes ORDER BY id,(turn=%(selected)s) DESC"""
    query = f"SELECT * FROM ({query}) unique_notes ORDER BY t,id"
    params = {"group": group and group["conversation"], "term": term, "selected": selected}
    shown: list[Row] = []
    result: Row = {"messages": shown, "more_messages": False}
    async with conn.cursor("during", row_factory=dict_row) as cursor:
        await cursor.execute(query.encode(), params)
        async for row in cursor:
            if not _allowed(row):
                continue
            note = {"t": stamp(row["t"]), "mode": row["mode"], "text": row["text"]}
            hit = term and row["turn"] == selected and row["pos"]
            if len(shown) < _LIMIT:
                shown.append(note)
                if hit:
                    term = ""
            else:
                result["more_messages"] = True
                if hit:
                    result["message_match"] = note | {"text": _excerpt(row, term)}
                if hit or not term:
                    break
    return result
