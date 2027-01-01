"""The prepared day and a one-month calendar. No recordings or files opened here."""

from datetime import date as Day
from datetime import datetime
from zoneinfo import ZoneInfo

from psycopg import AsyncConnection
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer import civil, refresh
from airsweeper.viewer.api.summary import _open
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.paging import stamp
from airsweeper.viewer.refresh import day


async def _local(
    conn: AsyncConnection, chosen: Day | None, words: str, zone: ZoneInfo
) -> JSONResponse:
    # The worker writes London pages only. Never serve a London report with
    # different from/to instants; rebuild the requested window read-only.
    await conn.execute("SET LOCAL jit=off")
    if chosen is None:
        [(latest,)] = await (
            await conn.execute(
                """SELECT (max(greatest(start,
                start+seconds*interval '1 second'-interval '1 microsecond')) AT TIME ZONE %s)::date
                FROM recording""",
                (zone.key,),
            )
        ).fetchall()
        if latest is not None:
            # Only events beyond the last recording date can move the latest
            # page. Unknown duration must not hide these later receptions.
            _, after = day.bounds(latest, zone)
            [(event_date,)] = await (
                await conn.execute(
                    "SELECT (max(t) AT TIME ZONE %s)::date FROM radio.event WHERE t>=%s",
                    (zone.key, after),
                )
            ).fetchall()
            latest = event_date or latest
        chosen = latest or datetime.now(zone).date()
    start, end = day.bounds(chosen, zone)
    calendar = await day.calendar(conn, chosen, zone)
    age = await refresh.status(conn, day.STEP)
    found = (
        await day._make(conn, chosen, zone=zone, words=words)
        if chosen.isoformat() in calendar
        else None
    )
    return JSONResponse(
        {
            **age,
            "date": chosen.isoformat(),
            "from": stamp(start),
            "to": stamp(end),
            "calendar": calendar,
            "state": "ready" if found else "absent",
            "page": found[0] if found else None,
            "built": stamp(datetime.now(zone)) if found else None,
            "history": day.HISTORY,
        }
    )


async def show(request: Request) -> JSONResponse:
    """Read a civil date (London by default) and optionally find words in its calls."""
    given = request.query_params.get("date")
    zone = civil.read_zone(request.query_params.get("zone", day.ZONE.key))
    words = request.query_params.get("words", "").strip()
    if len(words) > 80 or "\x00" in words:
        raise Problem("bad_words", "Choose up to 80 characters to find in calls.")
    chosen = None
    if given is not None:
        try:
            chosen = Day.fromisoformat(given)
            if chosen.isoformat() != given or not 1 < chosen.year < 9999:
                raise ValueError
        except ValueError as error:
            raise Problem("bad_date", "Choose a date such as 2025-10-26.") from error
    async with _open(request) as conn:
        if not await day.available(conn):
            raise Problem("not_migrated", "Set up the viewer tables for daily summaries.", 503)
        if zone != day.ZONE:
            return await _local(conn, chosen, words, zone)
        if chosen is None:
            [(latest,)] = await (
                await conn.execute("""SELECT coalesce((SELECT max(day) FROM viewer_derived.day_page),
                    (SELECT (max(start) AT TIME ZONE 'Europe/London')::date FROM recording))""")
            ).fetchall()
            chosen = latest or datetime.now(day.ZONE).date()
        start, end = day.bounds(chosen)
        month = chosen.replace(day=1)
        rows = await conn.execute(
            """SELECT day,due,built,member_stamp,CASE WHEN day=%s THEN body END
            FROM viewer_derived.day_page WHERE day>=%s AND day<%s::date+interval '1 month'
            ORDER BY day""",
            (chosen, month, month),
        )
        calendar = []
        state, page, built, saved = "absent", None, None, None
        async for date, due, made, member_stamp, body in rows:
            calendar.append(date.isoformat())
            if date == chosen:
                state = "pending" if due else "ready"
                if not due:
                    page, built, saved = body, stamp(made), member_stamp
        if page and words:
            matches, current = await day.conversations(conn, chosen, words)
            if saved == current:
                page["matches"] = matches
            else:
                # A regroup may have committed before the next worker check.
                # Never mix live word matches with picks from the old groups.
                state, page, built = "pending", None, None
        # Ask about the harvest queue, without recomputing the stamp of every
        # recording to serve a prepared page. The worker marks affected dates due.
        age = await refresh.status(conn)
        [(last,)] = await (
            await conn.execute(
                "SELECT (SELECT at FROM viewer_derived.refreshed WHERE step=%s)", (day.STEP,)
            )
        ).fetchall()
        age["refreshed"] = stamp(last) if last else None
        if (
            state == "absent"
            and await (
                await conn.execute(
                    """SELECT 1 FROM recording WHERE start<%s AND
                (start>=%s OR start+seconds*interval '1 second'>%s) LIMIT 1""",
                    (end, start, start),
                )
            ).fetchone()
        ):
            # The first recording step has not reached this date yet.
            state = "pending"
        age["loading"] |= state == "pending" or (last is None and bool(calendar))
        return JSONResponse(
            {
                **age,
                "date": chosen.isoformat(),
                "from": stamp(start),
                "to": stamp(end),
                "calendar": calendar,
                "state": state,
                "page": page,
                "built": built,
                "history": day.HISTORY,
            }
        )


routes = [Route("/day", show)]
