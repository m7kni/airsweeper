"""Compare periods using Search's matches, copy decisions and recorded passbands."""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import datetime, timedelta
from itertools import groupby
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

from psycopg import AsyncConnection
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer import receptions, refresh
from airsweeper.viewer.api.search import _filter
from airsweeper.viewer.api.summary import _open
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.paging import stamp
from airsweeper.viewer.query import Filter, match, walk
from airsweeper.viewer.query.filter import Exactly, Range
from airsweeper.viewer.refresh.receptions import STEP

_LIMIT = 5000
_HOUR = timedelta(hours=1)
Row = dict[str, Any]


class Item(NamedTuple):
    t: datetime
    hz: int
    kind: str
    seconds: float | None
    transmission: int


async def choices(request: Request) -> JSONResponse:
    """List receivers and the latest capture start, without reading any frames."""
    async with _open(request) as conn:
        rows = await (
            await conn.execute(
                "SELECT radio,max(start) FROM recording GROUP BY radio ORDER BY radio"
            )
        ).fetchall()
    last = max((t for _, t in rows if t), default=None)
    return JSONResponse(
        {"receivers": [name for name, _ in rows if name], "latest": stamp(last) if last else None}
    )


async def _items(conn: AsyncConnection, given: Filter) -> list[Item] | None:
    # The same time walk and kind-specific indexes as Search. Never present the
    # first page (or an interrupted walk) as the whole period.
    found = await walk.walk(
        conn, await match.compile(conn, given), None, _LIMIT + 1, walk.Clock(1.5)
    )
    if found.place or len(found.rows) > _LIMIT:
        return None
    if not found.rows:
        return []
    ids = [row.event for row in found.rows]
    links = await receptions.links(conn, "SELECT id FROM hits WHERE kind IN ('call','message')")
    # A choice outside this filter still identifies the transmission. It must
    # not move its receptions to a different hour or change the Search link.
    query = f"""WITH hits AS MATERIALIZED (
        SELECT id,t,freq_hz,kind,seconds FROM event WHERE id=ANY(%s::bigint[])),
        copies AS ({links})
        SELECT h.t,h.freq_hz,h.kind::text,h.seconds,coalesce(c.peer,h.id)
        FROM hits h LEFT JOIN copies c ON c.call=h.id AND c.preferred AND NOT c.separate
        ORDER BY h.t,h.id"""
    return [Item(*row) async for row in await conn.execute(query.encode(), (ids,), prepare=False)]


def _band(frequency: Exactly | Range) -> str:
    """Closed and open edges in whole Hz, for intersection with recorded bands."""
    if isinstance(frequency, Exactly):
        return f"[{frequency.hz - frequency.tolerance},{frequency.hz + frequency.tolerance + 1})"
    low = "" if frequency.low is None else math.ceil(frequency.low)
    high = "" if frequency.high is None else math.ceil(frequency.high)
    if frequency.above is not None:
        low = math.floor(frequency.above) + 1
    if frequency.upto is not None:
        high = math.floor(frequency.upto) + 1
    return f"[{low},{high})"


async def _coverage(
    conn: AsyncConnection, given: Filter, channels: list[int]
) -> dict[int | None, list[tuple[datetime, datetime]]]:
    # One union of overlapping spans for the selected bands together and one
    # per busy channel. Never add up the hours of simultaneous recordings.
    rows = await conn.execute(
        """WITH recorded AS MATERIALIZED (
        SELECT b.band,b.span * tstzrange(%(start)s,%(end)s) AS span
        FROM viewer_derived.recorded_band b JOIN recording r ON r.uid=b.recording
        WHERE b.span && tstzrange(%(start)s,%(end)s) AND b.band && ANY(%(bands)s::int8range[])
          AND (%(all)s OR r.radio=ANY(%(receivers)s::text[]))
          AND (%(every)s OR r.uid=ANY(%(recordings)s::uuid[])))
        SELECT hz,lower(t),upper(t) FROM unnest(%(hz)s::bigint[]) hz
        CROSS JOIN LATERAL unnest((SELECT range_agg(span) FROM recorded WHERE hz IS NULL OR band @> hz)) t""",
        {
            "start": given.start,
            "end": given.end,
            "bands": [_band(f) for f in given.frequencies] or ["(,)"],
            "all": not given.receivers,
            "receivers": list(given.receivers),
            "every": not given.recordings,
            "recordings": list(given.recordings),
            "hz": [None, *channels],
        },
    )
    result = defaultdict(list)
    async for hz, start, end in rows:
        result[hz].append((start, end))
    return result


def _gaps(items: list[Item]) -> list[Row]:
    """The longest clear gaps between matching calls on each frequency.

    A link includes the calls on both sides, including ties. An overlapping
    shorter call never shortens the duration of a longer one.
    """
    gaps = []
    last: dict[int, tuple[datetime, datetime]] = {}
    for item in items:
        if item.kind != "call":
            continue
        if item.hz in last:
            start, end = last[item.hz]
            if item.t > end:
                gaps.append(
                    {
                        "from": stamp(start),
                        "to": stamp(item.t + timedelta(microseconds=1)),
                        "hz": item.hz,
                        "seconds": (item.t - end).total_seconds(),
                    }
                )
        if item.seconds is None:
            last.pop(item.hz, None)
        else:
            until = item.t + timedelta(seconds=item.seconds)
            if item.hz not in last or until >= last[item.hz][1]:
                last[item.hz] = (item.t, until)
    return sorted(gaps, key=lambda g: g["seconds"], reverse=True)[:5]


async def _series(conn: AsyncConnection, given: Filter, zone: ZoneInfo, items: list[Item]) -> Row:
    start, end = given.start, given.end
    assert start and end
    by_channel = defaultdict(list)
    for item in items:
        by_channel[item.hz].append(item)
    busy = sorted(by_channel, key=lambda hz: (-len(by_channel[hz]), hz))[:10]
    spans = await _coverage(conn, given, busy)

    def cell(a: datetime, b: datetime, rows: list[Item], hz: int | None = None) -> Row:
        covered = sum(
            (min(b, y) - max(a, x)).total_seconds() for x, y in spans[hz] if x < b and y > a
        )
        tx = len({row.transmission for row in rows if row.kind != "frame"})
        return {
            "from": stamp(a),
            "to": stamp(b),
            "hz": hz,
            "receptions": len(rows),
            "transmissions": tx,
            "frames": sum(row.kind == "frame" for row in rows),
            "covered_seconds": covered,
            "receptions_per_hour": len(rows) * 3600 / covered if covered else None,
            "transmissions_per_hour": tx * 3600 / covered if covered else None,
        }

    # Step in real time, not by adding an hour to a wall clock. Re-evaluate
    # the wall minutes each time (a zone need not be a whole hour from UTC).
    hours = []
    a = start
    pos = 0
    while a < end:
        local = a.astimezone(zone)
        elapsed = timedelta(
            minutes=local.minute, seconds=local.second, microseconds=local.microsecond
        )
        b = a + min(end - a, _HOUR - elapsed)
        first = pos
        while pos < len(items) and items[pos].t < b:
            pos += 1
        hours.append((a, b, items[first:pos]))
        a = b
    days = []
    for _, group in groupby(hours, key=lambda h: h[0].astimezone(zone).date()):
        day = list(group)
        days.append(cell(day[0][0], day[-1][1], [row for _, _, rows in day for row in rows]))
    return {
        "total": cell(start, end, items),
        "hours": [cell(*hour) for hour in hours],
        "days": days,
        "channels": [cell(start, end, by_channel[hz], hz) for hz in busy],
        "gaps": _gaps(items),
    }


async def show(request: Request) -> JSONResponse:
    """One complete period, or a request to narrow it. Ends are exclusive as in Search."""
    given, read = _filter(request.query_params)
    zone = ZoneInfo(request.query_params.get("zone") or "Europe/London")
    if (
        not given.start
        or not given.end
        or given.start.year == 1
        or given.end.year == 9999
        or given.end - given.start > timedelta(days=8)
    ):
        raise Problem("bad_time", "Choose a start and end no more than eight days apart.")
    async with _open(request) as conn:
        if not await receptions.available(conn):
            raise Problem("no_coverage", "Set up the viewer tables to compare recordings.", 503)
        state = await refresh.status(conn, STEP)
        items = await _items(conn, given)
        if items is None:
            return JSONResponse(
                {
                    "complete": False,
                    "message": f"Too much activity to compare at once. Choose a shorter period or add filters (up to {_LIMIT} items per period).",
                }
            )
        series = await _series(conn, given, zone, items)
    return JSONResponse({"complete": True, **state, "filter": given.json(), "read": read, **series})


routes = [Route("/analysis", show), Route("/analysis/choices", choices)]
