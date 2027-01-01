"""Compare periods using Search's matches, copy decisions and recorded passbands."""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timedelta
from itertools import groupby
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

from psycopg import AsyncConnection, errors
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

# A busy six-hour period has about 19,000 ordinary items in the mixed fixture.
_LIMIT = 25_000
_HOUR = timedelta(hours=1)
_CHANNELS = 10
_KINDS = ("call", "message")
Row = dict[str, Any]


class Item(NamedTuple):
    t: datetime
    hz: int
    kind: str
    seconds: float | None
    transmission: int
    event: int  # for joining identity roles, never part of a reply


async def choices(request: Request) -> JSONResponse:
    """List receivers and suggest two recorded spans for the receiver and band filters."""
    given, _ = _filter(request.query_params)
    async with _open(request) as conn:
        rows = await (
            await conn.execute(
                "SELECT radio,max(start) FROM recording GROUP BY radio ORDER BY radio"
            )
        ).fetchall()
        query = f"""SELECT lower(r.span),upper(r.span) FROM ({receptions.BANDS}) r
            WHERE r.band && ANY(%(bands)s::int8range[])
              AND (%(all)s OR r.radio=ANY(%(receivers)s::text[]))
              AND (%(every)s OR r.uid=ANY(%(recordings)s::uuid[]))
              AND (%(before)s::timestamptz IS NULL OR lower(r.span)<%(before)s)
            ORDER BY lower(r.span) DESC,upper(r.span) DESC LIMIT 1"""
        scope = _scope(given)
        periods = []
        before = None
        for _ in range(2):
            row = await (await conn.execute(query, scope | {"before": before})).fetchone()
            if row is None:
                break
            start, end = row
            end = min(end, before) if before else end
            # Bound long captures and avoid giving both periods the same samples.
            periods.append({"from": stamp(max(start, end - 6 * _HOUR)), "to": stamp(end)})
            before = start
    last = max((t for _, t in rows if t), default=None)
    return JSONResponse(
        {
            "receivers": [name for name, _ in rows if name],
            "latest": stamp(last) if last else None,
            "periods": periods,
        }
    )


# The loader indexes members by call and by conversation, not by copy_of.
# Give the shared resolver just the pairs from relevant conversations. Include
# neighbours outside the filter: a known copy cannot also be a likely match.
_KNOWN = """(h.kind='call' AND EXISTS (
    SELECT FROM radio.conversation_members m WHERE m.call=h.id AND
        (m.copy_of IS NOT NULL OR EXISTS (SELECT FROM radio.conversation_members p
            WHERE p.conversation=m.conversation AND p.copy_of=m.call OFFSET 0)) OFFSET 0))"""
_MEMBERS = """WITH nearby AS (
        SELECT DISTINCT m.conversation FROM event e
        CROSS JOIN LATERAL (SELECT conversation FROM radio.conversation_members
            WHERE call=e.id OFFSET 0) m
        WHERE h.kind='call' AND e.kind='call'
            AND e.t BETWEEN h.t-interval '100 ms' AND h.t+interval '100 ms'),
    pairs AS MATERIALIZED (
        SELECT p.* FROM nearby n CROSS JOIN LATERAL (SELECT call,copy_of
            FROM radio.conversation_members WHERE conversation=n.conversation
            AND copy_of IS NOT NULL OFFSET 0) p),
    conversation_members AS MATERIALIZED (
        SELECT call,copy_of FROM pairs UNION SELECT copy_of,NULL::bigint FROM pairs)"""


async def _items(conn: AsyncConnection, given: Filter) -> list[Item] | None:
    await conn.execute("SET LOCAL jit=off")
    compiled = await match.compile(conn, given)
    if compiled.nothing:
        return []
    clock = walk.Clock(1.5)
    select = """SELECT e.id,e.t,e.freq_hz,e.kind,e.seconds,r.uid AS recording,e.event_key
        FROM event e JOIN recording r ON r.id=e.recording_id"""
    if compiled.kinds and not (
        compiled.terms or compiled.edits or compiled.corrected or "position" in given.has
    ):
        # Separate branches let the planner use the partial time index of each
        # kind. Keep the hits in this statement, without sorting them for paging
        # and fetching each event a second time by id. Kinds are a closed list.
        source = " UNION ALL ".join(
            f"{select} WHERE e.kind='{kind}' AND {compiled.where}" for kind in compiled.kinds
        )
        params = compiled.params
    else:
        # Search also considers other sources for edits, words and positions.
        found = await walk.walk(conn, compiled, None, _LIMIT + 1, clock)
        if found.place or len(found.rows) > _LIMIT:
            return None
        if not found.rows:
            return []
        source = f"{select} WHERE e.id=ANY(%(ids)s::bigint[])"
        params = {"ids": [row.event for row in found.rows]}
    # Without a known link, only another recording of the signature can match.
    # Use the worker's indexes, including peers outside this filter. OFFSET 0
    # keeps these probes local rather than joining all pairs of like messages.
    # Calls can also be linked by the loader without any comparable evidence.
    grouped = await refresh.existing(conn, "radio.conversation_members")
    links = await receptions.links(conn, "SELECT h.id")
    candidates = f"""SELECT h.id,h.kind,h.t FROM hits h
        WHERE (SELECT count(*) FROM hits)<=%(limit)s AND ({_KNOWN if grouped else "FALSE"} OR
            (h.kind IN ('message','call') AND EXISTS (SELECT FROM viewer_derived.reception a
                WHERE a.recording=h.recording AND a.key=h.event_key AND EXISTS (
                    SELECT FROM viewer_derived.reception b WHERE b.signature=a.signature
                    AND b.t BETWEEN a.t-interval '100 ms' AND a.t+interval '100 ms'
                    AND b.recording<>a.recording OFFSET 0) OFFSET 0)))"""
    # Resolve only one candidate at a time with LATERAL. With a single wide
    # join the planner may read all events before testing the candidates.
    # A choice outside this filter still identifies the transmission. It must
    # not move its receptions to a different hour or change the Search link.
    query = f"""WITH hits AS MATERIALIZED ({source} LIMIT %(limit)s+1),
        candidates AS MATERIALIZED ({candidates}),
        copies AS (SELECT h.id,c.peer FROM candidates h CROSS JOIN LATERAL (
            {_MEMBERS if grouped else ""}
            SELECT peer FROM ({links}) linked WHERE preferred AND NOT separate) c)
        SELECT h.t,h.freq_hz,h.kind::text,h.seconds,coalesce(c.peer,h.id),h.id
        FROM hits h LEFT JOIN copies c ON c.id=h.id
        ORDER BY h.t,h.id"""
    try:
        async with clock.limit(conn):
            cursor = await conn.execute(query.encode(), params | {"limit": _LIMIT}, prepare=False)
            if cursor.rowcount > _LIMIT:
                return None
            return [Item(*row) async for row in cursor]
    except errors.QueryCanceled:
        return None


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


def _scope(given: Filter) -> Row:
    return {
        "bands": [_band(f) for f in given.frequencies] or ["(,)"],
        "all": not given.receivers,
        "receivers": list(given.receivers),
        "every": not given.recordings,
        "recordings": list(given.recordings),
    }


async def _coverage(
    conn: AsyncConnection, given: Filter, channels: list[int]
) -> dict[int | None, list[tuple[datetime, datetime]]]:
    # One union of overlapping spans for the selected bands together and one
    # per busy channel. Never add up the hours of simultaneous recordings.
    rows = await conn.execute(
        f"""WITH recorded AS MATERIALIZED (
        SELECT r.band,r.span * tstzrange(%(start)s,%(end)s) AS span
        FROM ({receptions.BANDS}) r
        WHERE r.span && tstzrange(%(start)s,%(end)s) AND r.band && ANY(%(bands)s::int8range[])
          AND (%(all)s OR r.radio=ANY(%(receivers)s::text[]))
          AND (%(every)s OR r.uid=ANY(%(recordings)s::uuid[])))
        SELECT hz,lower(t),upper(t) FROM unnest(%(hz)s::bigint[]) hz
        CROSS JOIN LATERAL unnest((SELECT range_agg(span) FROM recorded WHERE hz IS NULL OR band @> hz)) t
        WHERE hz IS NULL OR hz <@ ANY(%(bands)s::int8range[])""",
        _scope(given) | {"start": given.start, "end": given.end, "hz": [None, *channels]},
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
            # Open the full preceding cluster, not just its last reception.
            start, end = last.get(item.hz, (item.t, until))
            last[item.hz] = (item.t, until) if item.t > end else (start, max(end, until))
    return sorted(gaps, key=lambda g: g["seconds"], reverse=True)[:5]


async def _series(
    conn: AsyncConnection, given: Filter, zone: ZoneInfo, items: list[Item], requested: list[int]
) -> Row:
    start, end = given.start, given.end
    assert start and end
    by_channel = defaultdict(list)
    for item in items:
        by_channel[item.hz].append(item)
    busy = sorted(by_channel, key=lambda hz: (-len(by_channel[hz]), hz))[:_CHANNELS]
    spans = await _coverage(conn, given, sorted(set(busy) | set(requested)))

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
        **(
            {"comparison_channels": [cell(start, end, by_channel[hz], hz) for hz in requested]}
            if requested
            else {}
        ),
    }


def _ordinary(given: Filter) -> Filter:
    # The unqualified chart is for activity we could read. Explicit signal
    # scopes and detailed Search filters keep their usual matching semantics.
    if (
        given.kinds
        or given.types
        or given.signal_groups
        or given.modulations
        or given.width_hz
        or given.message_group
        or given.words
        or given.exclude_words
        or given.identities
        or given.tags
        or given.exclude_tags
        or given.has
        or given.near
        or given.bbox
        or given.fields
    ):
        return given
    return replace(given, kinds=(*_KINDS, "frame") if given.routine else _KINDS)


async def show(request: Request) -> JSONResponse:
    """One complete period, or a request to narrow it. Ends are exclusive as in Search."""
    given, read = _filter(request.query_params)
    zone = ZoneInfo(request.query_params.get("zone") or "Europe/London")
    given = _ordinary(given)
    channels = request.query_params.getlist("channel")
    if len(channels) > _CHANNELS or any(
        not (hz.isascii() and hz.isdecimal() and len(hz) <= 15) for hz in channels
    ):
        raise Problem("bad_number", f"Give up to {_CHANNELS} channels in whole Hz.")
    requested = list(dict.fromkeys(map(int, channels)))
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
        series = await _series(conn, given, zone, items, requested)
    return JSONResponse({"complete": True, **state, "filter": given.json(), "read": read, **series})


routes = [Route("/analysis", show), Route("/analysis/choices", choices)]
