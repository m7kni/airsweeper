"""Checked position reports, with a trail only for a single recorded sender."""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import timedelta
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer.api.changes import tables
from airsweeper.viewer.api.search import _filter, _limit, _there
from airsweeper.viewer.api.summary import _name, _public
from airsweeper.viewer.paging import stamp
from airsweeper.viewer.query import search
from airsweeper.viewer.query.match import Match

_GAP = timedelta(hours=6)
_HANDSET = frozenset(("dmr-gps", "dmr-udt", "dmr-lip", "dmr-lrrp", "dmr-hytera", "dmr-locn"))

# Do not read decoder fields, text or raw bytes. The loader attaches a party only when exactly
# one source, sender or device was recorded for the checked fix. A destination is not evidence.
_POINTS = """SELECT e.event_key AS key,r.uid AS recording,e.t,e.kind::text AS kind,
    ST_Y(o.geog::geometry) AS latitude,ST_X(o.geog::geometry) AS longitude,
    o.altitude_m,o.speed_kmh,o.course_deg,o.format,p.scheme,p.value
    FROM radio.position o JOIN event e ON e.id=o.event_id JOIN recording r ON r.id=e.recording_id
    LEFT JOIN party p ON p.id=o.party_id
    WHERE e.id=ANY(%s) ORDER BY e.t DESC,e.uid DESC,r.uid DESC"""


async def _points(conn: AsyncConnection, _: Match, events: list[int]) -> list[dict[str, Any]]:
    if not events:
        return []
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(_POINTS, (events,))
        rows = await cursor.fetchall()
    stations: dict[str, dict[str, Any]] = {}
    earlier: dict[str, dict[str, Any]] = {}
    for row in reversed(rows):
        who = _public(row) if row["scheme"] and row["value"] else None
        if who:
            who = stations.setdefault(who["id"], who)
        row.pop("scheme", None)
        row.pop("value", None)
        form, kind = row.pop("format"), row.pop("kind")
        row["report"] = (
            "Handset location" if form in _HANDSET else
            "Text with position" if kind == "message" else "Position report"
        )  # fmt: skip
        for name in ("altitude_m", "speed_kmh", "course_deg"):
            if row[name] is not None and not math.isfinite(row[name]):
                row[name] = None
        row["recording"] = row["recording"].hex
        row["station"] = who
        row["previous"] = None
        row["gap"] = False
        if who:
            before = earlier.get(who["id"])
            if before and row["t"] - before["t"] > _GAP:
                row["gap"] = True
            elif before:
                row["previous"] = {name: before[name] for name in ("key", "recording")}
            earlier[who["id"]] = row
    for row in rows:
        row["t"] = stamp(row["t"])
    if stations:
        await _name(conn, list(stations.values()))
    return rows


async def positions(request: Request) -> JSONResponse:
    """List checked position reports for the search filter. Give 'after' back for earlier reports."""
    given, _ = _filter(request.query_params)
    given = replace(given, has=(*given.has, "position"))
    limit = _limit(request)
    async with tables(request.app.state.db.read()) as conn:
        await _there(conn)
        reply = await search.page(
            conn, given, request.query_params.get("after"), limit, project=_points
        )
    return JSONResponse(
        {"points": reply.pop("items"), "gap_seconds": int(_GAP.total_seconds()), **reply}
    )


routes = [Route("/positions", positions)]
