"""Seek in a measurement order, checking the filter and all peer tunings only for a batch."""

from __future__ import annotations

import hmac
from dataclasses import dataclass
from typing import Any

from psycopg import AsyncConnection, errors

from airsweeper.viewer import content, paging
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.query import tunings
from airsweeper.viewer.query.match import Match
from airsweeper.viewer.query.walk import FIRST, NIL, Clock, Found, Place, Row

# Match items.known_length for calls without an audio measurement. An encrypted
# search window is not an audio length. Keep the existing event value for other kinds.
LENGTH = f"""coalesce(c.audio_seconds,CASE WHEN e.kind='call' AND {content.ENCRYPTED}
    AND coalesce(e.fields->>'time_basis',e.fields->'decoded'->>'time_basis',
        e.fields->'facts'->>'time_basis') IN ('range','elapsed') THEN NULL ELSE e.seconds END)"""

# Normalise to descending, newest first on ties. Oldest reverses all three time keys.
ORDERS = {
    "oldest": "0::int",
    "frequency": "-e.freq_hz",
    "strongest": "coalesce(e.snr_db,'-Infinity'::real)",
    "longest": f"coalesce({LENGTH},'-Infinity'::real)",
    "shortest": f"coalesce(-{LENGTH},'-Infinity'::real)",
}
_START = Place(paging._Place(0).t)


@dataclass(frozen=True)
class _Candidate:
    row: Row
    value: float | int

    @property
    def key(self) -> tuple[float | int, Place]:
        return self.value, self.row.place


def _check(last: _Candidate | None, best: _Candidate | None) -> int:
    # The signed token has a spare twelve-digit count on ordered pages. Do not
    # reveal measurements or internal IDs of rejected candidates in it.
    measures = [(item.row.event, item.value) for item in (last, best) if item]
    tag = hmac.digest(paging._KEY.get(), repr(measures).encode(), "sha256")
    return 1 + int.from_bytes(tag[:4])


async def _read(conn: AsyncConnection, sql: str, params: dict[str, Any]) -> list[_Candidate]:
    rows = await conn.execute(sql.encode(), params, prepare=False)
    return [_Candidate(Row(*row[:4]), row[4]) async for row in rows]


async def page(
    conn: AsyncConnection,
    match: Match,
    sort: str,
    place: Place | None,
    check: int,
    progress: str,
    limit: int,
    clock: Clock,
) -> tuple[Found, int, str]:
    """Return an exclusive raw boundary, its check and any unfinished minimum search."""
    assert match.marker is not None
    value = ORDERS[sort]
    oldest = sort == "oldest"
    direction, comparison = ("ASC", ">") if oldest else ("DESC", "<")
    source = "event e JOIN recording r ON r.id=e.recording_id"
    if sort in ("longest", "shortest"):
        source += " LEFT JOIN call c ON c.event_id=e.id"
    given = match.filter
    # Keep the monthly frame partitions out even without an explicit kind filter.
    calls = given.call_visibility or match.kinds == ("call",)
    scope = "e.kind='call'" if calls else "TRUE"
    if not calls and match.kinds and (given.kinds or not (match.terms or match.edits)):
        kinds = ",".join(f"'{kind}'" for kind in match.kinds)
        scope = f"e.kind IN ({kinds})"
    select = f"SELECT e.t,e.uid,r.uid,e.id,{value} FROM {source} WHERE {scope} AND e.id<=%(_high)s"
    params = {"_high": match.marker, "_start": given.start, "_end": given.end}

    async def edge(at: Place) -> _Candidate:
        rows = await _read(
            conn,
            select + " AND (e.t,e.uid,r.uid)=(%(_t)s,%(_u)s,%(_r)s)",
            params | {"_t": at.t, "_u": at.uid, "_r": at.recording},
        )
        if not rows:
            raise Problem("list_expired", "The last item changed. Load the list again.", 410)
        return rows[0]

    last = await edge(place) if place and place != _START else None
    examined, best = 0, None
    scanning = bool(progress)
    if scanning:
        saved = paging._open(progress)
        examined = saved.marker
        if saved.uid != NIL:
            best = await edge(Place(saved.t, saved.uid, saved.recording))
    if check and _check(last, best) != check:
        raise Problem("list_expired", "The last item changed. Load the list again.", 410)
    if given.start:
        select += " AND e.t>=%(_start)s"
    if given.end:
        select += " AND e.t<%(_end)s"
    order = ",".join(f"{column} {direction}" for column in ("5", "1", "2", "3"))
    # A decimal reading like 0.1 must compare as float4 on both sides. Binding
    # Python's float as double precision can repeat an entire batch of ties.
    cast = "" if sort in ("oldest", "frequency") else "::real"
    seek = f" AND ({value},e.t,e.uid,r.uid) {comparison} (%(_v)s{cast},%(_t)s,%(_u)s,%(_r)s)"
    omitted = await tunings.others(conn, match, "SELECT unnest(%(_ids)s::bigint[])")
    accept = f"""SELECT e.id FROM event e JOIN recording r ON r.id=e.recording_id
        WHERE {scope} AND e.id=ANY(%(_ids)s) AND ({match.where}) AND e.id NOT IN ({omitted})"""
    found: list[Row] = []
    batch = max(100, 2 * limit)
    span = 10_000
    done = match.nothing
    while not done and len(found) < limit and clock.left > 0.02:
        sql = select
        if last:
            sql += seek
            params.update(_v=last.value, _t=last.row.t, _u=last.row.uid, _r=last.row.recording)
        # A catalogue without a measurement index can time out even before
        # filtering. Reduce disjoint ID ranges to their best candidate. Keep
        # that provisional winner private until every range has been seen.
        high = match.marker
        if scanning:
            high = min(high, examined + span)
            sql += " AND e.id>%(_low)s"
        sql += f" ORDER BY {order} LIMIT %(_size)s"
        try:
            async with clock.limit(conn):
                raw = await _read(
                    conn,
                    sql,
                    params | {"_high": high, "_low": examined, "_size": 1 if scanning else batch},
                )
            if scanning:
                if raw:
                    choose = min if oldest else max
                    best = choose([*raw, best] if best else raw, key=lambda item: item.key)
                if high < match.marker:
                    examined = high
                    continue
                raw = [best] if best else []
            if not raw:
                done = True
                break
            # Reset the statement timeout to reflect time spent finding this batch.
            ids = [one.row.event for one in raw]
            async with clock.limit(conn):
                accepted = await conn.execute(
                    accept.encode(), match.params | {"_ids": ids}, prepare=False
                )
                keep = {event async for (event,) in accepted}
        except errors.QueryCanceled:
            if last and last.row.place != place:
                break
            if scanning:
                span = max(1, span // 4)
            scanning = True
            continue
        for last in raw:
            if last.row.event in keep:
                found.append(last.row)
                if len(found) == limit:
                    break
        done = last == raw[-1] and not scanning and len(raw) < batch
        scanning = False
        examined, best = 0, None
    if done:
        return Found(found, None, FIRST), 0, ""
    progress = ""
    if scanning or not last:
        progress = paging._seal(paging._Place(examined, *(best.row.place if best else _START)))
    return (
        Found(found, last.row.place if last else _START, FIRST),
        _check(last, best),
        progress,
    )
