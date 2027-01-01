"""Checked position reports, with a trail only for a single recorded sender."""

from __future__ import annotations

import math
import sys
import time
from dataclasses import replace
from datetime import timedelta
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from airsweeper.harvest.copies import CARRIER
from airsweeper.viewer import content, export
from airsweeper.viewer.api.changes import body, tables
from airsweeper.viewer.api.collections import current, pair
from airsweeper.viewer.api.search import _filter, _limit, _there
from airsweeper.viewer.api.summary import _name, _public
from airsweeper.viewer.edits import store
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.paging import stamp
from airsweeper.viewer.query import search
from airsweeper.viewer.query.match import Match

_GAP = timedelta(hours=6)
_SAME = timedelta(seconds=0.1)  # a radio does not send its next report this soon
_SECONDS = 2 * search.SECONDS  # to start another read of the same page
_HANDSET = frozenset(("dmr-gps", "dmr-udt", "dmr-lip", "dmr-lrrp", "dmr-hytera", "dmr-locn"))

# Only project named motion, uncertainty and DMR application fields, never decoder objects,
# text or raw bytes.
# A trail uses the loader's unambiguous source, sender or device, never a destination.
_COLUMNS = """SELECT e.event_key AS key,r.uid AS recording,e.t,e.kind::text AS kind,
    ST_Y(o.geog::geometry) AS latitude,ST_X(o.geog::geometry) AS longitude,
    o.altitude_m,o.speed_kmh,o.course_deg,o.format,p.scheme,p.value,e.freq_hz,e.snr_db,r.radio AS receiver,
    protocol.name AS type,
    coalesce(e.fields#>'{decoded,accuracy_m}',e.fields->'accuracy_m') AS accuracy_m,
    coalesce(e.fields#>'{decoded,ambiguity}',e.fields->'ambiguity') AS ambiguity,
    CASE WHEN o.format='dmr-lrrp' THEN
        coalesce(e.fields#>'{decoded,vertical_speed_ms}',e.fields->'vertical_speed_ms') END AS vertical_speed_ms,
    CASE WHEN o.format='dmr-lrrp' THEN
        coalesce(e.fields#>'{decoded,altitude_accuracy_m}',e.fields->'altitude_accuracy_m') END AS altitude_accuracy_m,
    CASE WHEN o.format LIKE 'dmr-%%' THEN
        coalesce(e.fields#>'{decoded,mnis_application}',e.fields->'mnis_application') END AS mnis_application,
    CASE WHEN o.format LIKE 'dmr-%%' THEN
        coalesce(e.fields#>'{decoded,action}',e.fields->'action') END AS action"""
_SENDER = "LEFT JOIN party p ON p.id=o.party_id LEFT JOIN protocol ON protocol.id=e.protocol_id"
_POINTS = f"""{_COLUMNS}
    FROM radio.position o JOIN event e ON e.id=o.event_id JOIN recording r ON r.id=e.recording_id
    {_SENDER}"""
_ORDER = " ORDER BY e.t DESC,e.uid DESC,r.uid DESC"


async def _points(conn: AsyncConnection, _: Match, events: list[int]) -> list[dict[str, Any]]:
    if not events:
        return []
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(_POINTS + " WHERE e.id=ANY(%s)" + _ORDER, (events,))
        return await cursor.fetchall()


def _once(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each report once, by its clearest reading. A recording is read at several tunings.

    This looks at one page, so a filter for one of the tunings still finds the report.
    """
    kept: dict[tuple, list[dict[str, Any]]] = {}
    for row in sorted(
        rows, key=lambda row: -math.inf if row["snr_db"] is None else row["snr_db"], reverse=True
    ):
        names = ("recording", "format", "latitude", "longitude", "scheme", "value")
        same = kept.setdefault(tuple(row[name] for name in names), [])
        if not any(
            abs(one["t"] - row["t"]) < _SAME and abs(one["freq_hz"] - row["freq_hz"]) < CARRIER
            for one in same
        ):
            same.append(row)
    chosen = {id(row) for same in kept.values() for row in same}
    return [row for row in rows if id(row) in chosen]


async def _trails(conn: AsyncConnection, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What the screen gets of these reports, newest first."""
    stations: dict[str, dict[str, Any]] = {}
    earlier: dict[str, dict[str, Any]] = {}
    for row in reversed(rows):
        who = _public(row) if row["scheme"] and row["value"] else None
        if who:
            who = stations.setdefault(who["id"], who)
        for name in ("scheme", "value"):
            row.pop(name, None)
        form, kind = row["format"], row.pop("kind")
        row["report"] = (
            "Handset location" if form in _HANDSET else
            "Text with position" if kind == "message" else "Position report"
        )  # fmt: skip
        accuracy = row["accuracy_m"]
        if type(accuracy) not in (int, float) or not 0 < accuracy <= 20_000_000:
            row["accuracy_m"] = None
        ambiguity = row.pop("ambiguity")
        # APRS 1.2 uncompressed positions: hundredths of minutes, then up to four blanks.
        row["cell_minutes"] = None
        if form in ("aprs", "dstar-dprs"):
            digits = ambiguity if type(ambiguity) is int and 0 <= ambiguity <= 4 else 0
            row["cell_minutes"] = (0.01, 0.1, 1, 10, 60)[digits]
        for name in ("vertical_speed_ms", "altitude_accuracy_m"):
            value = row[name]
            floor = 0 if name == "altitude_accuracy_m" else -sys.float_info.max
            if type(value) not in (int, float) or not floor <= value <= sys.float_info.max:
                row.pop(name)
        for name in ("altitude_m", "speed_kmh", "course_deg", "snr_db"):
            if row[name] is not None and not math.isfinite(row[name]):
                row[name] = None
        application = row["mnis_application"]
        if type(application) is not int or not 0 <= application <= 255:
            row.pop("mnis_application")
        if not isinstance(row["action"], str) or not row["action"]:
            row.pop("action")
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
    given, read = _filter(request.query_params)
    given = replace(given, has=(*given.has, "position"))
    limit, after = _limit(request), request.query_params.get("after")
    points: list[dict[str, Any]] = []
    end = time.monotonic() + _SECONDS
    async with tables(request.app.state.db.read()) as conn:
        await _there(conn)
        while True:
            reply = await search.page(conn, given, after, limit - len(points), project=_points)
            points = _once(points + reply.pop("items"))
            after = reply["after"]
            # Copies leave room on the page. Half full is enough, so that each read is worth it.
            if reply["complete"] or 2 * len(points) >= limit or time.monotonic() > end:
                break
        points = await _trails(conn, points)
    if points:
        reply["empty"] = None
    return JSONResponse(
        {"points": points, "gap_seconds": int(_GAP.total_seconds()), "read": read, **reply}
    )


async def _named(conn: AsyncConnection, wanted: list[store.Place]) -> list[dict[str, Any]]:
    """Read exact receptions, excluding unchecked or protected positions."""
    if not wanted:
        return []
    await _there(conn)
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(
            f"""{_COLUMNS} FROM unnest(%s::text[],%s::uuid[]) w(key,recording)
            JOIN radio.recording r ON r.uid=w.recording JOIN {store.KEYED_EVENT.format(w="w")}
            JOIN radio.position o ON o.event_id=e.id {_SENDER}
            LEFT JOIN radio.call c ON c.event_id=e.id
            WHERE e.checked='passed' AND NOT {content.ENCRYPTED}{_ORDER}""",
            ([key for key, _ in wanted], [uid for _, uid in wanted]),
        )
        return await cursor.fetchall()


async def collection(request: Request) -> JSONResponse:
    """Plot only the checked positions actually saved in one collection view."""
    views = {"verified": True, "unverified": False, "no-verdict": None}
    view = request.query_params.get("view")
    if (view is not None and view not in (*views, "unlinked")) or len(
        request.query_params.getlist("view")
    ) > 1:
        raise Problem("bad_filter", "Choose one collection view.")
    async with tables(request.app.state.db.read()) as conn:
        book = await current(conn, "collection", str(request.path_params["id"]))
        if not book:
            raise Problem("no_collection", "This collection is no longer here.", 404)
        # Saved pairs are already bounded by the collection. Never substitute a moved link,
        # expand a guide's examples, or collapse exact saved receptions into preferred copies.
        wanted = [
            pair(item)
            for item in book["items"]
            if "key" in item
            and (view is None or (view in views and item["verified"] is views[view]))
        ]
        points = await _trails(conn, await _named(conn, wanted))
    return JSONResponse(
        {"name": book["name"], "points": points, "gap_seconds": int(_GAP.total_seconds())},
        headers={"Cache-Control": "private, no-store"},
    )


async def download(request: Request) -> Response:
    """Export the selected map reports after checking each one is still visible."""
    kind = request.url.path.rsplit(".", 1)[1]
    wanted = export.named_items((await body(request)).get("items"))
    async with tables(request.app.state.db.read()) as conn:
        rows = await _named(conn, wanted)
        if len(rows) != len(wanted):
            raise Problem(
                "changed_positions", "Reload the map before exporting these reports.", 409
            )
        points = await _trails(conn, rows)
    return Response(
        export.positions(points, kind),
        media_type=export.POSITION_MEDIA[kind],
        headers={
            "Content-Disposition": f'attachment; filename="positions.{kind}"',
            "Cache-Control": "no-store",
        },
    )


routes = [Route("/positions", positions), Route("/collections/{id:uuid}/positions", collection)] + [
    Route(f"/positions.{kind}", download, methods=["POST"]) for kind in export.POSITION_MEDIA
]
