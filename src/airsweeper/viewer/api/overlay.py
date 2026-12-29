"""Bounded workbench views of one recording. No decoded content is needed to draw an item."""

from __future__ import annotations

import asyncio
import math
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper import packs
from airsweeper.listen_metadata import unconfirmed_sensor
from airsweeper.viewer import content, ids, refresh
from airsweeper.viewer.api.items import known_length, place
from airsweeper.viewer.api.recordings import _band, _rows
from airsweeper.viewer.api.signal import _count, _number, _only, _signals
from airsweeper.viewer.api.summary import _open
from airsweeper.viewer.db import READ_SECONDS
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.names import title
from airsweeper.viewer.paging import stamp
from airsweeper.viewer.refresh import overlay as bins

_COLS = 64
_MOST = 250
_SHAPE = f"""e.id,e.event_key AS key,{bins.AT} AS second,e.freq_hz,e.seconds,e.bandwidth_hz,
    e.kind::text AS kind,e.checked::text AS checked,{content.ENCRYPTED} AS encrypted,
    coalesce(e.fields#>>'{{decoded,certainty}}',e.fields->>'certainty') AS certainty,
    p.name AS type,p.title,e.fields->'timing' AS timing,e.fields->'time_basis' AS basis,
    e.fields->'metadata_only' AS metadata_only,e.fields->'time_window_s' AS window_seconds,
    e.fields->'decoded'->'timing' AS dt,e.fields->'decoded'->'time_basis' AS db,
    e.fields->'decoded'->'metadata_only' AS dm,e.fields->'decoded'->'time_window_s' AS dw,
    e.fields->'facts'->'timing' AS ft,e.fields->'facts'->'time_basis' AS fb,
    e.fields->'facts'->'metadata_only' AS fm,e.fields->'facts'->'time_window_s' AS fw"""


def _positive(value: float | None) -> float | None:
    return value if value and math.isfinite(value) and value > 0 else None


def _public(row: dict[str, Any]) -> dict[str, Any]:
    """Only geometry and public classification, never arbitrary decoder fields."""

    def clue(*names: str) -> Any:
        return next((row[name] for name in names if row[name] is not None), None)

    seconds = known_length(
        row["kind"],
        row["seconds"],
        row["encrypted"],
        clue("timing", "dt", "ft"),
        clue("basis", "db", "fb"),
        clue("metadata_only", "dm", "fm"),
        clue("window_seconds", "dw", "fw"),
    )
    keys = ("key", "second", "freq_hz", "kind", "checked", "type")
    return {
        **{name: row[name] for name in keys},
        **({"unconfirmed": True} if unconfirmed_sensor(row["type"], row) else {}),
        "title": row["title"] or title(row["type"]),
        "seconds": _positive(seconds),
        "bandwidth_hz": _positive(row["bandwidth_hz"]),
        "identities": [],
    }


async def source(request: Request) -> JSONResponse:
    """Describe the recording bounds and optionally locate one public item in them."""
    _only(request, "key")
    uid = ids.recording(request.path_params["uid"])
    key = request.query_params.get("key")
    async with _open(request) as conn:
        rows = await _rows(
            conn,
            """SELECT uid,start,seconds,centre_hz,rate,setup->'capture' AS capture
                FROM recording WHERE uid=%(uid)s""",
            {"uid": uid},
        )
        if not rows:
            raise Problem("no_recording", "This recording is not in the search copy.", 404)
        [row] = rows
        low, high = _band(row)
        anchored = None
        if key and row["rate"]:
            [(found, _)], _ = await place(conn, ids.item(key), uid.hex)
            [item] = await _rows(
                conn,
                f"""SELECT {_SHAPE} FROM event e JOIN recording r ON r.id=e.recording_id
                LEFT JOIN protocol p ON p.id=e.protocol_id LEFT JOIN call c ON c.event_id=e.id
                WHERE e.uid=%(short)s AND e.event_key=%(key)s AND r.uid=%(uid)s""",
                {"uid": uid, "key": found, "short": found[:32]},
            )
            anchored = _public(item)
        storage = "clips" in request.app.state.settings.roots and bool(
            await refresh.existing(conn, "viewer_derived.clip_set")
        )
    return JSONResponse(
        {
            "recording": uid.hex,
            "start": stamp(row["start"]),
            "rate": row["rate"],
            "seconds": _positive(row["seconds"]),
            "low_hz": low,
            "high_hz": high,
            "item": anchored,
            "storage": storage,
            "uk_bands": [
                {"low_hz": band.low_hz, "high_hz": band.high_hz, "name": band.name}
                for band in packs.bandplan("uk").bands
                if low is not None
                and high is not None
                and band.low_hz < high
                and band.high_hz > low
            ],
        }
    )


def _window(request: Request) -> dict[str, Any]:
    first, stop, low, high = (_number(request, n) for n in ("first", "stop", "low", "high"))
    if (
        first is None
        or stop is None
        or low is None
        or high is None
        or not (0 <= first < stop and 0 <= low < high)
    ):
        raise Problem(
            "bad_window", "Give first and stop in recording seconds and low and high in Hz."
        )
    mode = request.query_params.get("mode", "items")
    check = request.query_params.get("check")
    frames = request.query_params.get("frames", "fold")
    type_ = request.query_params.get("type")
    if (
        mode not in ("density", "items")
        or check not in (None, "passed", "failed", "none")
        or frames not in ("fold", "show", "hide")
        or len(type_ or "") > 128
    ):
        raise Problem("bad_layer", "That workbench layer is not known.")
    who = ids.Identity.parse(value) if (value := request.query_params.get("id")) else None
    return {
        "uid": ids.recording(request.path_params["uid"]),
        "mode": mode,
        "first": first,
        "stop": stop,
        "low": low,
        "high": high,
        "check": check,
        "frames": frames,
        "type": type_,
        "scheme": who.scheme if who else None,
        "value": who.value if who else None,
        "network": who.network if who else "",
        "nx": _COLS,
        "ny": bins.ROWS,
    }


_FROM = """FROM recording r JOIN event e ON e.recording_id=r.id
    LEFT JOIN protocol p ON p.id=e.protocol_id"""
_FILTERS = """WHERE r.uid=%(uid)s AND r.rate>0
        AND (%(check)s::text IS NULL OR e.checked=%(check)s::check_state)
        AND (%(type)s::text IS NULL OR p.name=%(type)s)
        AND (%(frames)s<>'hide' OR e.kind<>'frame')
        AND (%(scheme)s::text IS NULL OR (%(network)s='' AND EXISTS(
            SELECT FROM event_party x JOIN party w ON w.id=x.party_id
            WHERE x.event_id=e.id AND w.scheme=%(scheme)s AND w.value=%(value)s)))"""


async def _identities(conn: AsyncConnection, numbers: list[int]) -> dict[int, list[str]]:
    """Offer a few identities from the visible items, without a second discovery search."""
    rows = await conn.execute(
        """SELECT g.event,w.scheme,w.value FROM unnest(%s::bigint[]) AS g(event)
        CROSS JOIN LATERAL (SELECT DISTINCT p.scheme,p.value FROM event_party ep
            JOIN party p ON p.id=ep.party_id WHERE ep.event_id=g.event
            ORDER BY p.scheme,p.value LIMIT 8) w""",
        (numbers,),
    )
    result: dict[int, list[str]] = {}
    async for number, scheme, value in rows:
        result.setdefault(number, []).append(str(ids.Identity(scheme, value)))
    return result


# The outer query still checks each overlap and its public duration. Use the
# widest reach in a group only to rule out items that cannot touch the view.
_GROUPS = """FROM viewer_derived.overlay b LEFT JOIN protocol p ON p.id=b.protocol_id
    WHERE b.recording=%(uid)s AND b.first_s<%(stop)s
        AND (%(frames)s<>'hide' OR NOT b.frame)
        AND (%(type)s::text IS NULL OR p.name=%(type)s)
        AND (%(check)s::text IS NULL OR b.checked=%(check)s)"""
_NEAR = f"""FROM (SELECT unnest(b.ids) AS id {_GROUPS}
        AND (b.last_s>=%(first)s OR b.end_s>%(first)s)
        AND b.freq_hz+b.half_hz >= %(low)s AND b.freq_hz-b.half_hz < %(high)s) candidates
    CROSS JOIN LATERAL (SELECT * FROM event WHERE id=candidates.id OFFSET 0) e
    JOIN recording r ON r.id=e.recording_id LEFT JOIN protocol p ON p.id=e.protocol_id"""


async def _current(conn: AsyncConnection, uid: UUID) -> bool:
    """Use groups only for the exact load in this read-only snapshot."""
    if not await refresh.existing(conn, "viewer_derived.overlay"):
        return False
    row = await (
        await conn.execute(
            "SELECT stamp FROM viewer_derived.loaded WHERE recording=%s AND step=%s",
            (uid, bins.STEP),
        )
    ).fetchone()
    return bool(row and row[0] and row[0] == await refresh._stamp(conn, uid))


async def _visible_items(
    conn: AsyncConnection, values: dict[str, Any], current: bool
) -> list[dict[str, Any]] | None:
    """Count only visible marks against the cap, without buffering all possible overlaps."""
    items: dict[int, dict[str, Any]] = {}
    try:
        async with (
            asyncio.timeout(READ_SECONDS),
            conn.cursor("workbench_items", row_factory=dict_row) as cursor,
        ):
            cursor.itersize = 128
            # The database can find candidate overlaps using the stored duration. Some of those
            # durations are search windows. Apply the panel's length rule before counting marks.
            await cursor.execute(
                f"""WITH near AS (SELECT {_SHAPE} {_NEAR if current else _FROM}
                    LEFT JOIN call c ON c.event_id=e.id {_FILTERS}
                    AND e.freq_hz+greatest(0,e.bandwidth_hz::float8)/2 >= %(low)s
                    AND e.freq_hz-greatest(0,e.bandwidth_hz::float8)/2 < %(high)s)
                SELECT * FROM near WHERE second < %(stop)s
                    AND (second >= %(first)s OR second+seconds > %(first)s)""".encode(),
                values,
            )
            async for row in cursor:
                item = _public(row)
                if item["second"] < values["first"] and (
                    item["second"] + (item["seconds"] or 0) <= values["first"]
                ):
                    continue
                if len(items) == _MOST:
                    return None
                items[row["id"]] = item
    except TimeoutError:
        raise Problem(
            "overlay_busy",
            "The viewer could not finish checking these items. Zoom in or try again.",
            503,
            retry=True,
        ) from None
    if items:
        for number, people in (await _identities(conn, list(items))).items():
            items[number]["identities"] = people
    return sorted(items.values(), key=lambda item: (item["second"], item["key"]))


async def overlay(request: Request) -> JSONResponse:
    """Show density by time and frequency, or individual items where the view is sparse enough."""
    _only(request, "first", "stop", "low", "high", "mode", "type", "check", "id", "frames")
    values = _window(request)
    async with _open(request) as conn:
        current = await _current(conn, values["uid"])
        if values["mode"] == "items":
            items = await _visible_items(conn, values, current)
            if items is not None:
                return JSONResponse({"mode": "items", "items": items})
        starts = f"""SELECT {bins.AT} AS second,e.freq_hz,p.name,p.title,1 AS n {_FROM} {_FILTERS}
            AND e.freq_hz >= %(low)s AND e.freq_hz < %(high)s"""
        if current and not values["scheme"]:
            # A group entirely in one row counts once with its full weight. At a new
            # zoom boundary, expand only groups crossing a row or a viewport edge.
            starts = f"""SELECT second,freq_hz,name,title,CASE WHEN whole THEN events ELSE 1 END AS n
                FROM (SELECT b.*,p.name,p.title,b.first_s>=%(first)s AND b.last_s<%(stop)s AND
                        floor((b.first_s-%(first)s)/(%(stop)s-%(first)s)*%(ny)s)=
                        floor((b.last_s-%(first)s)/(%(stop)s-%(first)s)*%(ny)s) AS whole
                    {_GROUPS} AND b.last_s>=%(first)s
                    AND b.freq_hz >= %(low)s AND b.freq_hz < %(high)s) part
                CROSS JOIN LATERAL unnest(CASE WHEN whole THEN ARRAY[first_s] ELSE starts END) u(second)"""
        cells = await _rows(
            conn,
            f"""WITH starts AS ({starts})
            SELECT g.x,g.y,g.name,g.title,sum(n) AS count FROM starts
            CROSS JOIN LATERAL (SELECT
                least(%(nx)s-1,floor((freq_hz-%(low)s)/(%(high)s-%(low)s)*%(nx)s)::int) AS x,
                least(%(ny)s-1,floor((second-%(first)s)/(%(stop)s-%(first)s)*%(ny)s)::int) AS y,
                name,title) g
            WHERE second >= %(first)s AND second < %(stop)s
            GROUP BY GROUPING SETS ((g.x,g.y),(g.name,g.title))""",
            values,
        )
    return JSONResponse(
        {
            "mode": "density",
            "columns": _COLS,
            "rows": bins.ROWS,
            "cells": [[r["x"], r["y"], r["count"]] for r in cells if r["x"] is not None],
            "types": [
                [r["name"], r["title"] or title(r["name"])]
                for r in cells
                if r["x"] is None and r["name"]
            ],
        }
    )


async def clip_areas(request: Request) -> JSONResponse:
    """Mark the visible raw clip areas that pass the same policy as a redraw."""
    _only(request, "first", "samples", "low", "high")
    uid = ids.recording(request.path_params["uid"])
    first, samples = _count(request, "first", 0), _count(request, "samples")
    low, high = _number(request, "low"), _number(request, "high")
    if first is None or samples is None or low is None or high is None or not 0 <= low < high:
        raise Problem(
            "bad_window", "Give first and samples on the recording clock, and low and high in Hz."
        )
    return JSONResponse(await _signals(request).coverage(uid, first, first + samples, low, high))


routes = [
    Route("/recordings/{uid}/overlay-source", source),
    Route("/recordings/{uid}/overlay", overlay),
    Route("/recordings/{uid}/clip-areas", clip_areas),
]
