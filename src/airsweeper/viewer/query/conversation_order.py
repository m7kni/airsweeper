"""Rank whole conversations, keeping the usual search marker and call cursor."""

from __future__ import annotations

from psycopg import AsyncConnection, errors

from airsweeper.viewer.errors import Problem
from airsweeper.viewer.query.match import Match
from airsweeper.viewer.query.search import _dicts, _value
from airsweeper.viewer.query.walk import Clock, Place, candidates

# Larger scores come first. Oldest needs only the time of the first match.
_SCORE = {
    "oldest": "0",
    "most_calls": "count(*) FILTER (WHERE reception=1) OVER card",
    "longest": "sum(seconds) FILTER (WHERE reception=1) OVER card",
    "shortest": "-sum(seconds) FILTER (WHERE reception=1) OVER card",
}


def purpose(sort: str) -> str:
    """Bind each continuation to the selected order as well as the search."""
    if sort != "newest" and sort not in _SCORE:
        raise Problem("bad_sort", "Choose newest, oldest, longest, shortest or most_calls.")
    return f"conversations:{sort}"


def expired() -> Problem:
    """A regroup may have moved even a card other than the last one."""
    return Problem("list_expired", "The conversations changed. Load the list again.", 410)


async def partition(conn: AsyncConnection, match: Match, members: str) -> str:
    """Fingerprint the partition of existing calls, not the mutable names of groups.

    Adding an earlier call may rename a group and change every ordinal. Combine
    unordered member hashes per group, then hash again before combining groups
    so a split or join changes the result. Unlinked calls already stand alone.
    """
    groups = await _value(
        conn,
        f"""SELECT bit_xor(hashint8extended(members,0)) FROM (
            SELECT bit_xor(hashint8extended(call,coalesce(copy_of,0))) AS members
            FROM {members} WHERE call<=%s GROUP BY conversation HAVING count(*)>1) grouped""",
        (match.marker,),
    )
    return f"groups:{groups}"


async def ranked(
    conn: AsyncConnection,
    match: Match,
    members: str,
    sort: str,
    place: Place | None,
    limit: int,
    clock: Clock,
) -> tuple[list[str], Place | None]:
    """Seek from the last card's matching call, using the same snapshot for its score."""
    direction, comparison = ("ASC", ">=") if sort == "oldest" else ("DESC", "<=")
    order = ",".join(f"{name} {direction}" for name in ("t", "uid", "recording"))
    params = match.params | {"_limit": limit + 1 + int(place is not None)}
    seek = ""
    if place:
        params.update(_t=place.t, _uid=place.uid, _recording=place.recording)
        seek = f"""WHERE (score,t,uid,recording) {comparison} (
            SELECT score,t,uid,recording FROM cards
            WHERE (t,uid,recording)=(%(_t)s,%(_uid)s,%(_recording)s))"""
    # Rank receptions *after* filtering: even a match in a copy alone counts.
    # Prefer the original when it fits. Numeric addition is independent of plan order.
    query = f"""WITH hits AS (
        SELECT coalesce(m.conversation,'call '||e.id) AS name,e.t,e.uid,r.uid AS recording,
            coalesce(c.audio_seconds,e.seconds,0)::numeric AS seconds,
            row_number() OVER (PARTITION BY coalesce(m.copy_of,e.id)
                ORDER BY m.copy_of IS NOT NULL,e.id) AS reception
        FROM event e JOIN recording r ON r.id=e.recording_id
        LEFT JOIN call c ON c.event_id=e.id LEFT JOIN {members} m ON m.call=e.id
        WHERE ({await candidates(conn, match)}) AND ({match.where})),
    cards AS (
        SELECT DISTINCT ON (name) name,t,uid,recording,{_SCORE[sort]} AS score
        FROM hits WINDOW card AS (PARTITION BY name) ORDER BY name,{order})
    SELECT name,t,uid,recording FROM cards {seek} ORDER BY score DESC,{order} LIMIT %(_limit)s"""
    try:
        async with clock.limit(conn):
            rows = await _dicts(conn, query, params)
    except errors.QueryCanceled as error:
        raise Problem("sort_timeout", "Choose a shorter time range or sort by newest.") from error
    if place:
        if not rows:
            raise expired()
        rows = rows[1:]  # The inclusive seek also checks the previous card still exists.
    following = None
    if len(rows) > limit:
        rows = rows[:limit]
        last = rows[-1]
        following = Place(last["t"], last["uid"], last["recording"])
    return [row["name"] for row in rows], following
