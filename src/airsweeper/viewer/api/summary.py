"""Counts and overviews from the summary tables. None of these reads the items themselves."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, LiteralString
from zoneinfo import ZoneInfo

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer import refresh
from airsweeper.viewer.api.changes import tables
from airsweeper.viewer.edits.store import copy_there
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.ids import Identity
from airsweeper.viewer.names import title
from airsweeper.viewer.paging import stamp
from airsweeper.viewer.refresh import identities as activity
from airsweeper.viewer.refresh import summaries

_MOST = 1000
_HOUR = timedelta(hours=1)
Span = tuple[datetime, datetime]


@asynccontextmanager
async def _open(request: Request) -> AsyncGenerator[AsyncConnection]:
    async with tables(request.app.state.db.read()) as conn:
        if not await copy_there(conn):
            raise Problem("no_copy", "The search copy is not there now.", 503, retry=True)
        yield conn


def _time(request: Request, name: str) -> datetime:
    try:
        # A plus sign in an address means a space.
        value = datetime.fromisoformat(request.query_params.get(name, "").replace(" ", "+"))
        value = value.astimezone(UTC) if value.tzinfo else None
    except ValueError, OverflowError:
        value = None
    if not value or value != value.replace(minute=0, second=0, microsecond=0):
        message = f"{name} must be a whole hour with its time zone, such as 2025-01-01T20:00Z."
        raise Problem("bad_time", message)
    return value


def _span(request: Request) -> Span:
    start, end = _time(request, "from"), _time(request, "to")
    if start >= end:
        raise Problem("bad_time", "from must be before to.")
    return start, end


def _limit(request: Request) -> int:
    text = request.query_params.get("limit", "100")
    if not (text.isascii() and text.isdigit() and len(text) < 10 and int(text)):
        raise Problem("bad_number", "limit must be a whole number above 0.")
    return min(int(text), _MOST)


def _hertz(request: Request, name: str) -> int | None:
    text = request.query_params.get(name)
    if text is None:
        return None
    if not (text.isascii() and text.isdigit() and len(text) < 16):
        raise Problem("bad_number", f"{name} must be a whole number of hertz.")
    return int(text)


def _zone(request: Request) -> str | None:
    """The time zone whose days are wanted, or None for one row over the whole time."""
    name = request.query_params.get("days")
    if name is None:
        return None
    try:
        return ZoneInfo(name).key
    except (ValueError, OSError, KeyError) as error:
        raise Problem("bad_zone", "days must be a time zone, such as Europe/London.") from error


def _who(request: Request) -> Identity | None:
    text = request.query_params.get("identity")
    return Identity.parse(text) if text is not None else None


async def _rows(conn: AsyncConnection, query: str, values: dict[str, Any]) -> list[dict[str, Any]]:
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(query.encode(), values)
        rows = await cursor.fetchall()
    for row in rows:
        row |= {name: stamp(value) for name, value in row.items() if isinstance(value, datetime)}
    return rows


async def counts(conn: AsyncConnection, span: Span) -> dict[str, Any]:
    """How many items there are of each kind, type, receiver and check state, and in each hour.

    Faint bursts are apart, because they may be nothing at all. "windows" are places where a
    search noted only some energy.
    """
    values = {"start": span[0], "end": span[1]}
    rows = await _rows(
        conn,
        f"""WITH part AS MATERIALIZED (SELECT a.hour,a.kind::text AS kind,a.checked::text AS checked,
                a.encrypted,a.protocol_id,a.recording_id,sum(a.events)::bigint AS events
            FROM {await summaries.activity(conn)} a WHERE a.hour>=%(start)s AND a.hour<%(end)s
            GROUP BY 1,2,3,4,5,6)
        SELECT grouping(a.kind,p.name,r.radio,a.checked,a.encrypted,a.hour) AS level,a.kind,
            coalesce(p.name,'') AS type,r.radio AS receiver,a.checked,a.encrypted,a.hour,
            sum(a.events)::bigint AS events
        FROM part a JOIN radio.recording r ON r.id=a.recording_id
        LEFT JOIN radio.protocol p ON p.id=a.protocol_id
        GROUP BY GROUPING SETS ((a.kind),(p.name),(r.radio),(a.checked),(a.encrypted),(a.hour,a.kind),())
        ORDER BY a.hour,events DESC,a.kind,p.name,r.radio,a.checked""",
        values,
    )

    def each(level: int, name: str) -> list[dict[str, Any]]:
        return [{name: r[name], "events": r["events"]} for r in rows if r["level"] == level]

    hours: dict[str, dict[str, int]] = {}
    for row in rows:
        if row["level"] == 0b011110:
            hours.setdefault(row["hour"], {})[row["kind"]] = row["events"]
    faint: list[dict[str, Any]] = []
    if await refresh.existing(conn, "radio.burst_activity"):
        faint = await _rows(
            conn,
            """SELECT a.hour,r.radio AS receiver,sum(a.bursts)::bigint AS bursts,
                sum(a.empty)::bigint AS windows
            FROM radio.burst_activity a JOIN radio.recording r ON r.id=a.recording_id
            WHERE a.hour>=%(start)s AND a.hour<%(end)s GROUP BY 1,2 ORDER BY 1,2""",
            values,
        )
    return {
        "events": sum(row["events"] or 0 for row in rows if row["level"] == 0b111111),
        "encrypted": sum(r["events"] for r in each(0b111101, "encrypted") if r["encrypted"]),
        "kinds": each(0b011111, "kind"),
        "types": [{**one, "title": title(one["type"])} for one in each(0b101111, "type")],
        "receivers": each(0b110111, "receiver"),
        "checks": each(0b111011, "checked"),
        "hours": [{"hour": hour, "kinds": kinds} for hour, kinds in hours.items()],
        "faint": {
            "bursts": sum(row["bursts"] for row in faint),
            "windows": sum(row["windows"] for row in faint),
            "hours": faint,
        },
    }


async def channels(
    conn: AsyncConnection, low: int | None = None, high: int | None = None, limit: int = _MOST
) -> list[dict[str, Any]]:
    """Every frequency with its types. A band has its lower edge and not its upper one."""
    return await _rows(
        conn,
        """SELECT freq_hz,sum(events)::bigint AS events,min(first_t) AS first,max(last_t) AS last,
            jsonb_agg(jsonb_build_object('type',protocol,'kind',kind,'events',events)
                ORDER BY events DESC,protocol,kind) AS types
        FROM viewer_derived.channel WHERE freq_hz>=coalesce(%(low)s::bigint,0)
            AND (%(high)s::bigint IS NULL OR freq_hz<%(high)s)
        GROUP BY 1 ORDER BY 1 LIMIT %(limit)s""",
        {"low": low, "high": high, "limit": limit},
    )


_IDENTITY: LiteralString = """(SELECT id FROM viewer_derived.identity
    WHERE scheme=%(scheme)s AND value=%(value)s)"""
_DAY: LiteralString = """(CASE WHEN %(zone)s::text IS NOT NULL
    THEN (hour AT TIME ZONE %(zone)s)::date::text END)"""


def _values(span: Span, zone: str | None, who: Identity | None, limit: int) -> dict[str, Any]:
    if who and who.network:
        # The search copy does not know networks yet.
        raise Problem("no_network", "Identities have no network yet. Leave it empty.")
    return {
        "start": span[0],
        "end": span[1],
        "zone": zone,
        "limit": limit,
        "scheme": who.scheme if who else None,
        "value": who.value if who else None,
    }


def _public(row: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    scheme, value = row.pop(prefix + "scheme"), row.pop(prefix + "value")
    return {"id": str(Identity(scheme, value)), "scheme": scheme, "value": value, "name": None}


async def _name(conn: AsyncConnection, shown: list[dict[str, Any]]) -> None:
    """Add the owner's names from the edits themselves, so that none is older than the last edit."""
    rows = await conn.execute(
        "SELECT identity,name FROM viewer.name WHERE identity=ANY(%s) ORDER BY at",
        ([one["id"] for one in shown],),
    )
    names = dict(await rows.fetchall())
    for one in shown:
        one["name"] = names.get(one["id"])


async def identities(
    conn: AsyncConnection,
    span: Span,
    zone: str | None = None,
    who: Identity | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """The busiest identities in this time, or in each day of it, with items by role and kind."""
    only: LiteralString = f"AND identity={_IDENTITY}" if who else ""
    rows = await _rows(
        conn,
        f"""WITH counts AS MATERIALIZED (
            SELECT {_DAY} AS day,identity,roles,kind,sum(events) AS events,min(first_t) AS first,max(last_t) AS last
            FROM viewer_derived.identity_hour WHERE hour>=%(start)s AND hour<%(end)s {only} GROUP BY 1,2,3,4),
        ranked AS (SELECT day,identity,sum(events) AS total,min(first) AS first,max(last) AS last
            FROM counts GROUP BY 1,2 ORDER BY day DESC,total DESC,identity LIMIT %(limit)s),
        uses AS (SELECT c.day,c.identity,role,c.kind,sum(c.events)::bigint AS events FROM counts c
            JOIN ranked r ON r.identity=c.identity AND r.day IS NOT DISTINCT FROM c.day
            CROSS JOIN LATERAL unnest(c.roles) x(role) GROUP BY 1,2,3,4)
        SELECT r.day,i.scheme,i.value,r.first,r.last,
            jsonb_agg(jsonb_build_object('role',role,'kind',kind,'events',events)
                ORDER BY events DESC,role,kind) AS uses
        FROM ranked r JOIN uses u ON u.identity=r.identity AND u.day IS NOT DISTINCT FROM r.day
        JOIN viewer_derived.identity i ON i.id=r.identity GROUP BY r.day,i.id,r.first,r.last,r.total
        ORDER BY r.day DESC,r.total DESC,i.id""",
        _values(span, zone, who, limit),
    )
    found = [{"identity": _public(row), **row} for row in rows]
    await _name(conn, [row["identity"] for row in found])
    return found


async def pairs(
    conn: AsyncConnection,
    span: Span,
    zone: str | None = None,
    who: Identity | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Who talks to whom, the busiest pairs first. An item that names several of either is left out."""
    only: LiteralString = f"AND {_IDENTITY} IN (sender,receiver)" if who else ""
    rows = await _rows(
        conn,
        f"""SELECT f.day,a.scheme AS a_scheme,a.value AS a_value,
            b.scheme AS b_scheme,b.value AS b_value,f.events,f.calls,f.first,f.last
        FROM (SELECT {_DAY} AS day,sender,receiver,sum(events)::bigint AS events,
                coalesce(sum(events) FILTER (WHERE kind='call'),0)::bigint AS calls,
                min(first_t) AS first,max(last_t) AS last
            FROM viewer_derived.pair_hour WHERE hour>=%(start)s AND hour<%(end)s {only}
            GROUP BY 1,2,3 ORDER BY day DESC,events DESC,sender,receiver LIMIT %(limit)s) f
        JOIN viewer_derived.identity a ON a.id=f.sender
        JOIN viewer_derived.identity b ON b.id=f.receiver
        ORDER BY f.day DESC,f.events DESC,a.id,b.id""",
        _values(span, zone, who, limit),
    )
    found = [{"from": _public(row, "a_"), "to": _public(row, "b_"), **row} for row in rows]
    await _name(conn, [row[side] for row in found for side in ("from", "to")])
    return found


def _reply(state: dict[str, Any], name: str, rows: list[Any], limit: int) -> JSONResponse:
    return JSONResponse({**state, name: rows[:limit], "more": len(rows) > limit})


async def show_counts(request: Request) -> JSONResponse:
    """Count items by kind, type, receiver, check state and hour, and faint bursts apart.

    "from" and "to" are whole hours, and "to" is left out.
    """
    span = _span(request)
    async with _open(request) as conn:
        return JSONResponse({**await refresh.status(conn), **await counts(conn, span)})


async def show_channels(request: Request) -> JSONResponse:
    """List the frequencies in use with their types. Give "low" and "high" in hertz for a band."""
    low, high, limit = _hertz(request, "low"), _hertz(request, "high"), _limit(request)
    async with _open(request) as conn:
        rows = await channels(conn, low, high, limit + 1)
        return _reply(await refresh.status(conn, summaries.CHANNELS), "channels", rows, limit)


async def show_identities(request: Request) -> JSONResponse:
    """List the busiest identities, or one of them. "days" names a time zone to split by day."""
    asked = _span(request), _zone(request), _who(request)
    limit = _limit(request)
    async with _open(request) as conn:
        rows = await identities(conn, *asked, limit + 1)
        return _reply(await refresh.status(conn, activity.STEP), "identities", rows, limit)


async def show_pairs(request: Request) -> JSONResponse:
    """List who talks to whom. Takes the same choices as the list of identities."""
    asked = _span(request), _zone(request), _who(request)
    limit = _limit(request)
    async with _open(request) as conn:
        rows = await pairs(conn, *asked, limit + 1)
        return _reply(await refresh.status(conn, summaries.PARTIES), "pairs", rows, limit)


routes = [
    Route("/summary/counts", show_counts),
    Route("/summary/channels", show_channels),
    Route("/summary/identities", show_identities),
    Route("/summary/pairs", show_pairs),
]
