"""Find matching items newest first, in small steps inside a time limit.

A step looks at one stretch of a table that is sorted by time, and the condition from match.py
decides. The walk ends when it has enough, when nothing is left or when the time is up. It then
says how far back it looked, and the next walk goes on from there. So a rare filter gives an honest
part of the answer and never a blank page.

The tables, from the most to the least selective:

- Edits, for a tag or another edit of the owner.
- Positions, for a checked report even when all the recent traffic is unrelated.
- Links, the loader's index by identity and time, for identities together with routine frames.
- Rows, the search rows, for words and for identities without routine frames.
- Items, the big table itself, one stretch of time after another.
"""

from __future__ import annotations

import math
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, NamedTuple, Protocol
from uuid import UUID

from psycopg import AsyncConnection, errors

from airsweeper.viewer import paging
from airsweeper.viewer.edits import store
from airsweeper.viewer.query import tunings
from airsweeper.viewer.query.match import Match
from airsweeper.viewer.query.message import HEADERS

NIL = UUID(int=0)
FIRST = timedelta(hours=1)  # the first stretch of the big table
_AIM = 0.2  # seconds for one step
_SHORTEST = timedelta(seconds=1)
_LONGEST = timedelta(days=3650)
_LEAST, _FIRST, _MOST = 10, 200, 5_000  # rows of a smaller table in one step


class Place(NamedTuple):
    """A place in every list. What was seen lies at or after it, and the rest before it."""

    t: datetime
    uid: UUID = NIL
    recording: UUID = NIL


class Row(NamedTuple):
    t: datetime
    uid: UUID
    recording: UUID
    event: int  # only for the present snapshot; never sent

    @property
    def place(self) -> Place:
        return Place(self.t, self.uid, self.recording)


@dataclass(slots=True)
class Found:
    rows: list[Row]
    place: Place | None  # where to go on; none when everything was looked at
    stretch: timedelta


@dataclass(slots=True)
class Clock:
    """The time that is left, and a savepoint around each statement that may use it up."""

    seconds: float
    begun: float = field(default_factory=time.monotonic)

    @property
    def left(self) -> float:
        return self.seconds - (time.monotonic() - self.begun)

    @property
    def share(self) -> float:
        """How much of a usual step still fits well into the time that is left."""
        return min(1.0, max(0.02, 0.4 * self.left / _AIM))

    @asynccontextmanager
    async def limit(self, conn: AsyncConnection) -> AsyncGenerator[None]:
        async with conn.transaction():
            row = await (
                await conn.execute(
                    """SELECT current_setting('statement_timeout'),
                        set_config('statement_timeout',%s,true)""",
                    (str(max(10, round(self.left * 0.7 * 1000))),),
                )
            ).fetchone()
            yield
            # A savepoint that ends well keeps its settings, so the next statement needs this.
            assert row
            await conn.execute("SELECT set_config('statement_timeout',%s,true)", (row[0],))


def _before(place: Place, table: str, uid: str, recording: str) -> tuple[str, dict[str, Any]]:
    """What comes after this place in a list. Written out, so that the word index can use it."""
    if place.uid == NIL:
        return f"{table}.t<%(_t)s", {"_t": place.t}
    return (
        f"""{table}.t<=%(_t)s AND ({table}.t<%(_t)s OR {uid}<%(_uid)s
            OR ({uid}=%(_uid)s AND {recording}<%(_recording)s))""",
        {"_t": place.t, "_uid": place.uid, "_recording": place.recording},
    )


class Table(Protocol):
    """Looks at one stretch. Returns the matching rows in it, and the place where it ends."""

    async def step(
        self, conn: AsyncConnection, place: Place, want: int, clock: Clock
    ) -> tuple[list[Row], Place | None]: ...


def _next(size: int, share: float, took: float) -> int:
    """How many rows to read in the next step, so that it takes about as long as it should."""
    return min(_MOST, max(_LEAST, round(size / share * min(4.0, _AIM * share / max(0.001, took)))))


async def _rows(conn: AsyncConnection, query: str, values: dict[str, Any]) -> list[Any]:
    # Not prepared: a general plan would not know how rare a value is.
    return await (await conn.execute(query.encode(), values, prepare=False)).fetchall()


@dataclass(slots=True)
class Items:
    match: Match
    floor: datetime
    stretch: timedelta

    async def step(
        self, conn: AsyncConnection, place: Place, want: int, clock: Clock
    ) -> tuple[list[Row], Place | None]:
        share = clock.share
        low = max(self.floor, place.t - max(_SHORTEST, self.stretch * share))
        before, values = _before(place, "e", "e.uid", "r.uid")
        conditions = " AND ".join([*self.match.received, "e.t>=%(_low)s", before])
        recording = "JOIN recording r ON r.id=e.recording_id"
        if self.match.lookup_recording:
            # A merge join by recording can check every frame in a burst and sort
            # them all before LIMIT. Keep the lookup inside the time scan instead.
            recording = (
                "CROSS JOIN LATERAL (SELECT * FROM recording WHERE id=e.recording_id OFFSET 0) r"
            )
        # Each kind apart, because the loader has an index by time for each of the rare ones.
        parts = []
        for kind in self.match.kinds or ("",):
            source = "event"
            if kind == "frame" and self.match.filter.message_group == "messages":
                # The single table has a JSON index. Monthly frames only have
                # the time index, so push the window inside the header lookup.
                window = "t>=%(_low)s AND t<=%(_t)s AND " if await paging.monthly(conn) else ""
                source = f"(SELECT * FROM event WHERE kind='frame' AND {window}{HEADERS} OFFSET 0)"
            parts.append(f"""(SELECT e.t,e.uid,r.uid AS recording,e.id FROM {source} e
                {recording}
                WHERE {f"e.kind='{kind}' AND " if kind else ""}{conditions}
                ORDER BY e.t DESC,e.uid DESC,r.uid DESC LIMIT %(_want)s)""")
        query = f"SELECT * FROM ({' UNION ALL '.join(parts)}) x ORDER BY 1 DESC,2 DESC,3 DESC LIMIT %(_want)s"
        begun = time.monotonic()
        try:
            async with clock.limit(conn):
                found = await _rows(
                    conn, query, {**self.match.params, **values, "_low": low, "_want": want}
                )
        except errors.QueryCanceled:
            self.stretch = max(_SHORTEST, self.stretch * share / 4)
            return [], place
        quicker = _AIM * share / max(0.001, time.monotonic() - begun)
        self.stretch = min(_LONGEST, max(_SHORTEST, self.stretch * min(8.0, quicker)))
        rows = [Row(*row) for row in found]
        if len(rows) == want:
            return rows, rows[-1].place
        return rows, Place(low) if low > self.floor else None


@dataclass(slots=True)
class _Smaller:
    """A table that only proposes items. The condition decides on each of them."""

    match: Match
    size: int = _FIRST

    def propose(self, place: Place) -> tuple[str, dict[str, Any], str]:
        """SQL for candidates with t, uid and recording, its values, and what is left to check."""
        raise NotImplementedError

    async def step(
        self, conn: AsyncConnection, place: Place, want: int, clock: Clock
    ) -> tuple[list[Row], Place | None]:
        size = max(_LEAST, round(self.size * clock.share))
        begun = time.monotonic()
        candidates, values, conditions = self.propose(place)
        query = f"""WITH c AS MATERIALIZED ({candidates} LIMIT %(_size)s)
            SELECT c.t,c.uid,c.recording,m.id FROM c LEFT JOIN LATERAL (
                SELECT e.id FROM recording r CROSS JOIN LATERAL (SELECT * FROM event
                    WHERE recording_id=r.id AND uid=c.uid OFFSET 0) e
                WHERE r.uid=c.recording AND {conditions}) m ON true
            ORDER BY 1 DESC,2 DESC,3 DESC"""
        try:
            async with clock.limit(conn):
                seen = await _rows(conn, query, {**self.match.params, **values, "_size": size})
        except errors.QueryCanceled:
            self.size = max(_LEAST, size // 4)
            return [], place
        self.size = _next(size, clock.share, time.monotonic() - begun)
        rows = [Row(*row) for row in seen if row[3] is not None]
        return rows, Place(*seen[-1][:3]) if len(seen) >= size else None


class Positions(_Smaller):
    """Only reports propose items. Take the time and both cursor keys from the current load."""

    def propose(self, place: Place) -> tuple[str, dict[str, Any], str]:
        before, values = _before(place, "e", "e.uid", "r.uid")
        scope = f" AND {self.match.position}" if self.match.position else ""
        if self.match.filter.start:
            scope += " AND o.t>=%(_start)s"
            values["_start"] = self.match.filter.start
        if self.match.marker is not None:
            scope += " AND o.event_id<=%(_marker)s"
            values["_marker"] = self.match.marker
        # Find the cutoff on the position time index, then read all ties at both ends before
        # comparing cursor keys. Already seen ties must not consume the next step.
        until = "<" if place.uid == NIL else "<="
        return (
            f"""WITH reports AS MATERIALIZED (
                    SELECT o.event_id FROM radio.position o
                    WHERE o.t{until}%(_t)s{scope} AND o.t>=coalesce((
                        SELECT min(t) FROM (SELECT o.t FROM radio.position o
                            WHERE o.t<%(_t)s{scope} ORDER BY o.t DESC LIMIT %(_size)s) edge
                    ),'-infinity'))
                SELECT e.t,e.uid,r.uid AS recording,o.event_id AS event
                FROM reports o CROSS JOIN LATERAL (
                    SELECT t,uid,recording_id FROM event WHERE id=o.event_id OFFSET 0
                ) e JOIN recording r ON r.id=e.recording_id
                WHERE {before} ORDER BY e.t DESC,e.uid DESC,r.uid DESC""",
            values,
            f"e.id=c.event AND {self.match.where}",
        )


class Rows(_Smaller):
    def propose(self, place: Place) -> tuple[str, dict[str, Any], str]:
        before, values = _before(place, "s", "s.uid", "s.recording")
        hints = " AND ".join([*self.match.hints, before])
        # The row must be made from this very load of the item, or its words may be old ones.
        return (
            f"""SELECT s.t,s.uid,s.recording,s.event FROM viewer_derived.search_item s WHERE {hints}
            ORDER BY s.t DESC,s.uid DESC,s.recording DESC""",
            values,
            " AND ".join(["e.id=c.event AND e.t=c.t", *self.match.unproven]),
        )


_OWNED = f"""viewer.item v JOIN recording r ON r.uid=v.recording
    JOIN {store.KEYED_EVENT.format(w="v")}"""


@dataclass(slots=True)
class Edits(_Smaller):
    chosen: str = "TRUE"

    def propose(self, place: Place) -> tuple[str, dict[str, Any], str]:
        # A reader replacement can move just one edited item. Resolve each full
        # key before applying the time boundary, even before edits are relinked.
        before, values = _before(place, "e", "e.uid", "r.uid")
        return (
            f"""SELECT e.t,e.uid,r.uid AS recording FROM {_OWNED}
            WHERE ({self.chosen}) AND {before}
            ORDER BY e.t DESC,e.uid DESC,r.uid DESC""",
            values,
            self.match.where,
        )


@dataclass(slots=True)
class Links:
    """Every item of an identity, by the loader's index. Items at the last moment come together."""

    match: Match
    parties: list[int]
    size: int = _FIRST
    hit_rate: float = 0.0

    async def step(
        self, conn: AsyncConnection, place: Place, want: int, clock: Clock
    ) -> tuple[list[Row], Place | None]:
        size = max(_LEAST, round(self.size * clock.share))
        if self.hit_rate >= 0.5 and want < size:
            size = max(_LEAST, min(size, math.ceil(want / self.hit_rate)))
        begun = time.monotonic()
        before, values = _before(place, "e", "e.uid", "r.uid")
        given = self.match.filter
        until = "<" if place.uid == NIL else "<="
        since = " AND x.t>=%(_start)s" if given.start else ""
        # The loader copies the event time to every party link. Keep it with
        # the ID so a lookup can rule out unrelated frame partitions.
        query = f"""WITH part AS MATERIALIZED (SELECT q.id AS party,x.event_id,x.t
                FROM unnest(%(_parties)s::bigint[]) q(id) CROSS JOIN LATERAL (SELECT x.event_id,x.t
                    FROM event_party x WHERE x.party_id=q.id AND x.t{until}%(_t)s{since}
                    ORDER BY x.t DESC FETCH FIRST %(_size)s ROWS WITH TIES) x),
            edge AS (SELECT max(least) AS t FROM (SELECT min(t) AS least,count(*) AS n FROM part GROUP BY party) p
                WHERE n>=%(_size)s),
            found AS (SELECT e.t,e.uid,r.uid AS recording,e.id FROM (SELECT DISTINCT event_id,t FROM part
                    WHERE t>=coalesce((SELECT t FROM edge),'-infinity')) c
                CROSS JOIN LATERAL (SELECT * FROM event WHERE id=c.event_id AND t=c.t OFFSET 0) e
                JOIN recording r ON r.id=e.recording_id
                WHERE {self.match.where} AND {before})
            SELECT edge.t,f.* FROM edge LEFT JOIN found f ON true ORDER BY 2 DESC,3 DESC,4 DESC"""
        values |= {"_parties": self.parties, "_size": size, "_start": given.start}
        try:
            async with clock.limit(conn):
                seen = await _rows(conn, query, {**self.match.params, **values})
        except errors.QueryCanceled:
            self.size = max(_LEAST, size // 4)
            return [], place
        self.size = _next(size, clock.share, time.monotonic() - begun)
        edge = seen[0][0]
        rows = [Row(*row[1:]) for row in seen if row[4] is not None]
        self.hit_rate = min(1.0, len(rows) / size)
        return rows, Place(edge) if edge else None


async def tables(
    conn: AsyncConnection, match: Match, floor: datetime, stretch: timedelta
) -> list[Table]:
    """The tables that together hold every match. An item can be in two of them."""
    if match.nothing:
        return []
    if match.edits:
        return [Edits(match, chosen=" AND ".join(match.edits))]
    if match.position:
        return [Positions(match)]
    if match.terms:
        found: list[Table] = []
        by_row, parties = await _ways(conn, match)
        if by_row:
            found.append(Rows(match))
        if parties:
            found.append(Links(match, parties))
        if match.touched:
            found.append(Edits(match, chosen=f"({' OR '.join(match.touched)})"))
        return found
    found = [Items(match, floor, stretch)]
    if match.corrected:
        found.append(Edits(match, chosen=f"({' OR '.join(match.corrected)})"))
    return found


async def _ways(conn: AsyncConnection, match: Match) -> tuple[bool, list[int]]:
    """Whether to read the search rows, and the identities whose links to read."""
    if not all(term.columns or term.people for term in match.terms):
        return False, []  # only an edit can have one of the words
    # The search rows do not have an identity that the worker has not numbered yet. It is new, so
    # it has few items, and the loader's own index has them all.
    new = any(one.number is None for term in match.terms for one in term.people)
    with_frames = new or match.kinds is None or "frame" in match.kinds
    by_row = any(term.columns for term in match.terms) or not with_frames
    if not with_frames or not all(term.people for term in match.terms):
        return by_row, []
    return by_row, await _quietest(
        conn, [[one.party for one in term.people] for term in match.terms]
    )


async def _quietest(conn: AsyncConnection, groups: list[list[int]]) -> list[int]:
    if len(groups) == 1:
        return groups[0]
    rows = await _rows(
        conn,
        """SELECT p.id,coalesce((SELECT sum(h.events) FROM viewer_derived.identity i
            JOIN viewer_derived.party_hour h ON h.identity=i.id
            WHERE i.scheme=p.scheme AND i.value=p.value),0) FROM party p WHERE p.id=ANY(%(all)s)""",
        {"all": [one for group in groups for one in group]},
    )
    busy = dict(rows)
    return min(groups, key=lambda group: sum(busy.get(one, 0) for one in group))


async def bounds(conn: AsyncConnection, match: Match) -> tuple[Place, datetime] | None:
    """The first place of the list and the earliest time in it, or None without any item."""
    if "transcript" in match.filter.has:
        row = await (
            await conn.execute("SELECT min(t),max(t) FROM event WHERE kind='call'")
        ).fetchone()
        assert row
        first, newest = row
    else:
        first, newest = await paging.times(conn)
    if first is None or newest is None:
        return None
    given = match.filter
    last = newest + timedelta(microseconds=1)
    return Place(min(given.end or last, last)), max(given.start or first, first)


async def walk(
    conn: AsyncConnection,
    match: Match,
    place: Place | None,
    want: int,
    clock: Clock,
    stretch: timedelta = FIRST,
    *,
    transmissions: bool = False,
) -> Found:
    """Up to "want" matching items after this place, or from the newest one on."""
    edges = await bounds(conn, match)
    if not edges:
        return Found([], None, stretch)
    first, floor = edges
    at: Place | None = place or first
    messages = match.filter.message_group == "messages"
    if messages and not place:
        # Start with a small time scan when there is no frame JSON index.
        stretch = timedelta(minutes=5) if await paging.monthly(conn) else timedelta(days=1)
    sources = await tables(conn, match, floor, stretch)
    if not sources:
        return Found([], None, stretch)
    rows: list[Row] = []
    while at and len(rows) < want and clock.left > 0.05:
        previous = at
        seen: dict[tuple[UUID, UUID], Row] = {}
        ends: list[Place] = []
        # A page of copies may hold only a handful of transmissions. Avoid one round
        # trip per tuning at its tail, and keep the extra lookups for counts bounded.
        batch = min(1000, max(100, want - len(rows))) if transmissions else want - len(rows)
        if messages:
            batch = max(400, batch)  # allow for several tunings of each message
        for source in sources:
            some, end = await source.step(conn, at, batch, clock)
            seen |= {(row.uid, row.recording): row for row in some}
            if end:
                ends.append(end)
        # Only down to here has every table been read.
        at = max(ends) if ends else None
        fresh = sorted((row for row in seen.values() if not at or row.place >= at), reverse=True)
        if transmissions and fresh:
            if len(fresh) > batch:
                fresh = fresh[:batch]
                at = fresh[-1].place
            # Include earlier pages and later steps when deciding which tuning wins.
            try:
                async with clock.limit(conn):
                    query = await tunings.others(
                        conn, match, "SELECT unnest(%(_events)s::bigint[])"
                    )
                    values = match.params | {"_events": [one.event for one in fresh]}
                    omitted = {one for (one,) in await _rows(conn, query, values)}
            except errors.QueryCanceled:
                at = previous
                break
            fresh = [one for one in fresh if one.event not in omitted]
        rows += fresh
    if len(rows) > want:
        rows = rows[:want]
        at = rows[-1].place
    items = next((one for one in sources if isinstance(one, Items)), None)
    return Found(rows, at, items.stretch if items else stretch)


async def _term_ids(conn: AsyncConnection, match: Match, *, live: bool) -> list[str]:
    parts = []
    if live:
        # Reports include live party links and edits before the worker catches up.
        # Either all terms match the search text, or at least one matches a link
        # or edit. The full predicate rejects stale search rows.
        if all(term.columns for term in match.terms):
            words = " AND ".join(term.words for term in match.terms)
            parts.append(f"SELECT s.event FROM viewer_derived.search_item s WHERE {words}")
        parties = sorted({one.party for term in match.terms for one in term.people})
    else:
        by_row, parties = await _ways(conn, match)
        if by_row:
            parts.append(f"""SELECT c.id FROM viewer_derived.search_item s JOIN recording o ON o.uid=s.recording
                CROSS JOIN LATERAL (SELECT id FROM event
                    WHERE id=s.event AND recording_id=o.id AND uid=s.uid OFFSET 0) c
                WHERE {" AND ".join(match.hints)}""")
    if parties:
        numbers = ",".join(map(str, parties))
        parts.append(f"SELECT event_id FROM event_party WHERE party_id IN ({numbers})")
    if match.touched:
        parts.append(f"SELECT e.id FROM {_OWNED} WHERE {' OR '.join(match.touched)}")
    return parts


async def follow_source(conn: AsyncConnection, match: Match, *, live: bool) -> str:
    """Seek each possible word or identity hit once, even on the monthly event view."""
    if not match.terms or match.nothing:
        return "event"
    parts = await _term_ids(conn, match, live=live)
    if not parts:
        return "(SELECT * FROM event WHERE false)"
    # Even a single source can return an event more than once. OFFSET 0
    # keeps the id lookup inside each arm of the monthly UNION ALL.
    return f"""(SELECT DISTINCT id FROM ({" UNION ALL ".join(parts)}) hits(id)) wanted
        CROSS JOIN LATERAL (SELECT * FROM event WHERE id=wanted.id OFFSET 0)"""


async def candidates(conn: AsyncConnection, match: Match) -> str:
    """SQL that is true for every match and that PostgreSQL can answer from a small table.

    For a statement that must read all matches at once. The condition still decides.
    """
    if match.nothing:
        return "FALSE"
    by_edit = (
        """(r.uid,e.uid) IN (SELECT v.recording,left(v.key,32)::uuid FROM viewer.item v WHERE {})"""
    )
    by_number = "e.id IN ({})"
    if match.edits:
        return by_edit.format(" AND ".join(match.edits))
    if match.terms:
        parts = await _term_ids(conn, match, live=False)
        if not parts:
            return "FALSE"
        return by_number.format(" UNION ".join(parts))
    if match.filter.message_group == "messages":
        return f"(e.kind='message' OR (e.kind='frame' AND {HEADERS}))"
    if match.corrected:
        chosen = f"({' OR '.join(match.corrected)})"
        plain = " AND ".join(match.received)
        return by_number.format(
            f"""SELECT e.id FROM event e JOIN recording r ON r.id=e.recording_id WHERE {plain}
            UNION SELECT e.id FROM event e JOIN recording r ON r.id=e.recording_id
            WHERE {by_edit.format(chosen)}"""
        )
    return "TRUE"
