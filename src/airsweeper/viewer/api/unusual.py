"""Compare the same local time window across five weeks in one read snapshot."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from psycopg import AsyncConnection
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer import receptions, refresh
from airsweeper.viewer.api import analysis
from airsweeper.viewer.api.identities import _shown
from airsweeper.viewer.api.summary import _name, _open
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.ids import Identity
from airsweeper.viewer.paging import stamp
from airsweeper.viewer.query import Filter
from airsweeper.viewer.refresh.receptions import STEP

type Subject = int | Identity
type Span = tuple[datetime, datetime]
type Row = dict[str, Any]
_KINDS = analysis._KINDS


def _covered(spans: list[Span]) -> float:
    """Union across an identity's channels too, not one hour per frequency."""
    total = 0.0
    until = datetime.min.replace(tzinfo=UTC)
    for start, end in sorted(spans):
        if end > until:
            total += (end - max(start, until)).total_seconds()
            until = end
    return total


@dataclass
class Evening:
    bounds: Span
    groups: dict[Subject, list[analysis.Item]]
    spans: dict[int | None, list[Span]]

    def sample(self, subject: Subject, channels: set[int]) -> Row:
        items = self.groups.get(subject, [])
        seconds = _covered([span for hz in channels for span in self.spans.get(hz, [])])
        return {
            "receptions": len(items),
            "transmissions": len({i.transmission for i in items}),
            "seconds": seconds,
        }


def _bounds(day: date, zone: ZoneInfo, after: time, before: time) -> Span:
    start = datetime.combine(day, after, zone).astimezone(UTC)
    until = day + timedelta(days=1) if before < after else day
    end = datetime.combine(until, before, zone).replace(fold=1).astimezone(UTC)
    # A clock jump can swallow a short window on one of the earlier dates.
    return start, max(start, end)


def _clock(text: str) -> time:
    value = time.fromisoformat(text)
    if value.isoformat(timespec="minutes") != text:
        raise ValueError
    return value


async def _pending(conn: AsyncConnection, evenings: list[Span]) -> str:
    """The loader knows the recording times even while the copy checks are behind."""
    rows = await conn.execute(
        """SELECT n FROM unnest(%s::timestamptz[],%s::timestamptz[])
            WITH ORDINALITY AS evening(lo,hi,n)
        WHERE lo<hi AND EXISTS (SELECT FROM recording r WHERE r.start<hi AND r.seconds>0
            AND r.start+r.seconds*interval '1 second'>lo)""",
        ([start for start, _ in evenings], [end for _, end in evenings]),
    )
    recorded = {n async for (n,) in rows}
    if 1 not in recorded:
        return "No recording for this evening has been loaded yet. Try another date."
    earlier = len(recorded) - 1
    if earlier < 2:
        return (
            f"Recordings cover {earlier} of 4 earlier evenings so far. "
            "Each channel needs at least an hour across two or more earlier evenings."
        )
    return "Imports or copy checks are unfinished. Compare again after refresh."


async def _evening(conn: AsyncConnection, bounds: Span) -> Evening | None:
    start, end = bounds
    if start == end:
        # A spring clock jump can erase this window. Keep its place in the
        # reply without reading items or counting it towards the baseline.
        return Evening(bounds, {}, {})
    given = Filter(start=start, end=end, kinds=_KINDS)
    items = await analysis._items(conn, given)
    if items is None:
        return None
    groups: dict[Subject, list[analysis.Item]] = defaultdict(list)
    by_event = {}
    for item in items:
        groups[item.hz].append(item)
        by_event[item.event] = item
    # Probe only the selected events, not every role of every control frame.
    rows = await conn.execute(
        """SELECT e.id,x.scheme,x.value FROM unnest(%s::bigint[]) e(id)
        CROSS JOIN LATERAL (SELECT DISTINCT p.scheme,p.value FROM event_party a
            JOIN party p ON p.id=a.party_id WHERE a.event_id=e.id OFFSET 0) x""",
        (list(by_event),),
    )
    async for event, scheme, value in rows:
        groups[Identity(scheme, value)].append(by_event[event])
    return Evening((start, end), groups, {})


def _rank(days: list[Evening]) -> Row:
    results: dict[str, list[Row]] = {
        "channels": [],
        "busier": [],
        "new": [],
        "quieter_channels": [],
        "quieter_identities": [],
    }
    omitted = 0
    for subject in {subject for day in days for subject in day.groups}:
        channels = {item.hz for d in days for item in d.groups.get(subject, [])}
        # Do not report a new identity just because a new band was added.
        if any(
            not days[0].spans.get(hz)
            or sum(bool(d.spans.get(hz)) for d in days[1:]) < 2
            or sum(_covered(d.spans.get(hz, [])) for d in days[1:]) < 3600
            for hz in channels
        ):
            omitted += 1
            continue
        samples = [d.sample(subject, channels) for d in days]
        now, *past = samples
        before = sum(s["transmissions"] for s in past)
        seconds = sum(s["seconds"] for s in past)
        increase = 3600 * now["transmissions"] / now["seconds"] - 3600 * before / seconds
        if not increase:
            continue
        row = {"samples": samples, "increase": increase}
        if isinstance(subject, int):
            results["channels" if increase > 0 else "quieter_channels"].append(
                row | {"hz": subject}
            )
        else:
            key = "quieter_identities" if increase < 0 else "busier" if before else "new"
            results[key].append(row | {"identity": _shown(subject)})
    for rows in results.values():
        rows.sort(
            key=lambda r: (-abs(r["increase"]), r["hz"] if "hz" in r else r["identity"]["id"])
        )
    return {
        "omitted": omitted,
        "totals": {k: len(v) for k, v in results.items()},
        **{k: v[:20] for k, v in results.items()},
    }


async def show(request: Request) -> JSONResponse:
    """Rank changes per covered hour, or explain why the comparison is unavailable."""
    try:
        zone = ZoneInfo(request.query_params.get("zone") or "Europe/London")
    except (ValueError, ZoneInfoNotFoundError) as error:
        raise Problem("bad_zone", "Choose a time zone such as Europe/London.") from error
    try:
        chosen = date.fromisoformat(request.query_params.get("date", ""))
        if not 1 < chosen.year < 9999:
            raise ValueError
    except ValueError as error:
        raise Problem("bad_date", "Choose an evening by date.") from error
    try:
        after = _clock(request.query_params.get("start", "18:00"))
        before = _clock(request.query_params.get("end", "00:00"))
        if after == before:
            raise ValueError
    except ValueError as error:
        raise Problem("bad_time", "Choose different start and end times as HH:MM.") from error
    async with _open(request) as conn:
        if not await receptions.available(conn):
            raise Problem("no_coverage", "Set up the viewer tables to compare recordings.", 503)
        state = await refresh.status(conn, STEP)
        evenings = [
            _bounds(chosen - timedelta(weeks=week), zone, after, before) for week in range(5)
        ]
        if state["loading"]:
            return JSONResponse(
                {
                    **state,
                    "complete": False,
                    "message": await _pending(conn, evenings),
                }
            )
        days = []
        for bounds in evenings:
            evening = await _evening(conn, bounds)
            if evening is None:
                return JSONResponse(
                    {
                        **state,
                        "complete": False,
                        "message": "Too many items to compare all five evenings. Try another date or use Analysis for a shorter period.",
                    }
                )
            days.append(evening)
        channels = sorted({hz for d in days for hz in d.groups if isinstance(hz, int)})
        periods = []
        for evening in days:
            start, end = evening.bounds
            if start < end:
                evening.spans = await analysis._coverage(
                    conn, Filter(start=start, end=end), channels
                )
            periods.append(
                {
                    "from": stamp(start),
                    "to": stamp(end),
                    "seconds": _covered(evening.spans.get(None, [])),
                }
            )
        ranking = _rank(days)
        await _name(
            conn,
            [
                row["identity"]
                for key in ("busier", "new", "quieter_identities")
                for row in ranking[key]
            ],
        )
    return JSONResponse({**state, "complete": True, "periods": periods, "kinds": _KINDS, **ranking})


routes = [Route("/unusual", show)]
