"""Things the owner follows. Reading never advances the shared read position."""

from __future__ import annotations

from uuid import uuid4

from psycopg import AsyncConnection, errors
from psycopg.types.json import Jsonb
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer import content, files, paging, receptions
from airsweeper.viewer.api.changes import body, tables
from airsweeper.viewer.api.search import _filter
from airsweeper.viewer.api.summary import _name, _open, _public, _zone
from airsweeper.viewer.edits import items, store
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.query import Filter, match, search, walk

_MOST = 50
_OVERVIEW_SECONDS = 2.0
_COUNT_SECONDS = 0.25
_MISSING = "You no longer follow this."
_STALE = "This list changed. Refresh it before marking it as seen."
# Editing tags or finishing an index pass can change the matching set below
# the load marker. Check its size and an order-independent checksum too.
_CHECK = """SELECT (lpad(to_hex(count(*)),16,'0') ||
    lpad(to_hex(coalesce(bit_xor(hashtextextended(key||recording::text,0)),0)),16,'0'))::uuid FROM fits"""
_FITS = """SELECT e.id,e.event_key AS key,r.uid AS recording,e.kind,e.t
    FROM {source} e JOIN recording r ON r.id=e.recording_id WHERE {where}"""
# A match in ANY copy counts. Queue the preferred one, but remember that the
# owner has seen the transmission even when a better copy arrives later.
_UNITS = """WITH fits AS MATERIALIZED ({fits}), copies AS MATERIALIZED ({links}),
    units AS (SELECT coalesce(x.peer,f.id) AS id,bool_or(s.key IS NOT NULL) AS seen
        FROM fits f LEFT JOIN copies x ON x.call=f.id AND x.preferred AND NOT x.separate
        LEFT JOIN viewer.follow_seen s ON s.follow=%(follow)s AND s.key=f.key AND s.recording=f.recording
        GROUP BY 1)"""
# Apply the conversation's sound policy before the cap, not to the totals.
# The player still checks the file itself at playback.
_REPORT = (
    _UNITS
    + """,
    heard AS MATERIALIZED (SELECT u.id,u.seen,e.kind,e.t,e.event_key AS key,r.uid AS recording,
            coalesce(e.t<%(marked)s::timestamptz,false) AS late
        FROM units u CROSS JOIN LATERAL (SELECT * FROM event WHERE id=u.id OFFSET 0) e
        JOIN recording r ON r.id=e.recording_id),
    audible AS (SELECT h.key,h.recording,h.t FROM heard h
        CROSS JOIN LATERAL (SELECT * FROM event WHERE id=h.id OFFSET 0) e
        JOIN call c ON c.event_id=h.id JOIN protocol p ON p.id=e.protocol_id
        WHERE NOT h.seen AND h.kind='call' AND c.mp3<>'' AND p.name=ANY(%(audible)s)
            AND NOT {encrypted}),
    speakers AS (SELECT p.scheme,p.value FROM heard h JOIN event_party a ON a.event_id=h.id
        JOIN party p ON p.id=a.party_id WHERE a.role IN ('sender','source','device')
        GROUP BY 1,2 HAVING NOT bool_or(h.seen) AND bool_or(NOT h.late)),
    calendar AS (SELECT (now() AT TIME ZONE %(zone)s)::date AS today),
    days AS (SELECT (t AT TIME ZONE %(zone)s)::date AS day,count(*) AS n FROM heard,calendar
        WHERE t >= ((today-6)::timestamp AT TIME ZONE %(zone)s)
            AND t < ((today+1)::timestamp AT TIME ZONE %(zone)s) GROUP BY 1)
    SELECT ({check}),count(*) FILTER (WHERE NOT seen AND NOT late),
        count(*) FILTER (WHERE NOT seen AND NOT late AND kind='call'),
        count(*) FILTER (WHERE NOT seen AND late),max(t),
        (SELECT count(*) FROM speakers),
        ARRAY(SELECT jsonb_build_object('scheme',scheme,'value',value) FROM speakers ORDER BY scheme,value LIMIT 12),
        ARRAY(SELECT jsonb_build_object('date',today-i,'count',coalesce(n,0))
            FROM calendar CROSS JOIN generate_series(6,0,-1) i LEFT JOIN days ON day=today-i ORDER BY i DESC),
        count(*) FILTER (WHERE NOT seen AND kind='call'),(SELECT count(*) FROM audible),
        ARRAY(SELECT jsonb_build_object('key',key,'rec',replace(recording::text,'-',''))
            FROM audible ORDER BY t DESC,key,recording LIMIT 100 OFFSET %(queue_offset)s),
        ARRAY(SELECT jsonb_build_object('key',key,'rec',replace(recording::text,'-',''),
            'kind',kind,'t',t,'late',late) FROM heard WHERE NOT seen ORDER BY t DESC,key,recording LIMIT 20)
    FROM heard"""
)


async def _fits(conn: AsyncConnection, found: match.Match) -> str:
    source = await walk.follow_source(conn, found, live=True)
    return _FITS.format(source=source, where=found.where)


async def _units(conn: AsyncConnection, found: match.Match) -> dict[str, str]:
    links = await receptions.links(
        conn, "SELECT id,key,recording FROM fits WHERE kind IN ('call','message')", keyed=True
    )
    return {"fits": await _fits(conn, found), "links": links}


async def index(request: Request) -> JSONResponse:
    """List follows. Opt in to unread counts with a bounded work budget."""
    overview = request.query_params.get("counts") == "1"
    async with tables(request.app.state.db.read()) as conn:
        rows = await conn.execute(
            "SELECT id,name,filters FROM viewer.follow WHERE listed ORDER BY lower(name),id LIMIT %s",
            (_MOST,),
        )
        choices = await rows.fetchall()
        follows: list[dict[str, str | int | None]] = [
            {"id": str(key), "name": name} for key, name, _ in choices
        ]
        if overview:
            available = await store.copy_there(conn)
            await conn.execute("SET LOCAL jit=off")
            budget = walk.Clock(_OVERVIEW_SECONDS)
            for follow, (key, _, filters) in zip(follows, choices, strict=True):
                follow["unread"] = None
                if not available or budget.left <= 0:
                    continue
                try:
                    async with walk.Clock(min(budget.left, _COUNT_SECONDS)).limit(conn):
                        found = await match.compile(conn, Filter.read(filters))
                        sql = _UNITS.format(**await _units(conn, found))
                        [(n,)] = await (
                            await conn.execute(
                                (sql + " SELECT count(*) FROM units WHERE NOT seen").encode(),
                                found.params | {"follow": key},
                            )
                        ).fetchall()
                    follow["unread"] = n
                except errors.QueryCanceled:
                    pass  # No count is better than calling a timed-out search empty.
        return JSONResponse({"follows": follows})


async def room(conn: AsyncConnection) -> None:
    """Apply one limit to all follows, including those made in Alerts."""
    [(size,)] = await (await conn.execute("SELECT count(*) FROM viewer.follow")).fetchall()
    if size >= _MOST:
        raise Problem("full", f"You can follow up to {_MOST} things. Stop following one first.")


async def follow(request: Request) -> JSONResponse:
    """Follow the same filter as Search, independent of later changes to a saved search."""
    asked = await body(request)
    name = asked.get("name")
    if not isinstance(name, str) or not name.strip() or len(name) > 120:
        raise Problem("bad_name", "Give this a name of up to 120 characters.")
    given, _ = _filter(asked)
    if not given.json():
        raise Problem("bad_filter", "Choose something to follow first.")
    async with tables(request.app.state.db.edit()) as conn:
        await match.compile(conn, given)
        await store.lock(conn)
        await room(conn)
        key = uuid4()
        await conn.execute(
            "INSERT INTO viewer.follow(id,name,filters,revision) VALUES (%s,%s,%s,%s)",
            (key, name.strip(), Jsonb(given.json()), uuid4()),
        )
    return JSONResponse({"id": str(key)}, 201)


async def report(request: Request) -> JSONResponse:
    """Show new activity, late imports and seven days, in UTC by default."""
    key = request.path_params["id"]
    zone = _zone(request) or "UTC"
    offset = request.query_params.get("queue_offset", "0")
    if not (offset.isascii() and offset.isdecimal() and len(offset) <= 9):
        raise Problem("bad_number", "queue_offset must be a whole number from zero.")
    previous = paging._open(request.query_params.get("marker", "")) if int(offset) else None
    async with _open(request) as conn:
        rows = await conn.execute(
            """SELECT name,filters,marked,revision,now(),(SELECT coalesce(max(id),0) FROM event)
            FROM viewer.follow WHERE listed AND id=%s""",
            (key,),
        )
        if not (row := await rows.fetchone()):
            raise Problem("gone", _MISSING, 404)
        name, filters, marked, revision, now, edge = row
        await conn.execute("SET LOCAL jit=off")
        if previous:
            if previous.recording != revision:
                raise Problem("stale", _STALE, 409)
            edge, now = previous.marker, previous.t
        found = await match.compile(conn, Filter.read(filters), edge if previous else None, now=now)
        _, age = await search._age(conn, found)
        query = _REPORT.format(
            **await _units(conn, found), check=_CHECK, encrypted=content.ENCRYPTED
        )
        params = {"follow": key, "marked": marked, "audible": sorted(files.AUDIBLE), "zone": zone}
        params["queue_offset"] = int(offset)
        rows = await conn.execute(query.encode(), found.params | params)
        [
            (checksum, new, calls, late, last, total, people, week, unseen, audible, queue, items)
        ] = await rows.fetchall()
        if previous and previous.uid != checksum:
            raise Problem("stale", _STALE, 409)
        marker = paging._seal(paging._Place(edge, now, checksum, revision))
        participants = [_public(one) for one in people]
        await _name(conn, participants)
    return JSONResponse(
        {
            **age,
            "name": name,
            "marker": marker,
            "marked": paging.stamp(marked) if marked else None,
            "last": paging.stamp(last) if last else None,
            "new": new,
            "calls": calls,
            "late": late,
            "participants": participants,
            "total_participants": total,
            "week": week,
            "unseen_calls": unseen,
            "audible_calls": audible,
            "queue": queue,
            "items": items,
        }
    )


async def seen(request: Request) -> JSONResponse:
    """Mark the matches up to the displayed snapshot. Do not swallow a concurrent load."""
    key = request.path_params["id"]
    place = paging._open(str((await body(request)).get("marker", "")))
    async with tables(request.app.state.db.edit()) as conn:
        await store.lock(conn)
        rows = await conn.execute(
            """UPDATE viewer.follow SET marked=%s,revision=%s WHERE listed AND id=%s AND revision=%s
            RETURNING filters""",
            (place.t, uuid4(), key, place.recording),
        )
        if not (row := await rows.fetchone()):
            raise Problem("stale", _STALE, 409)
        found = await match.compile(conn, Filter.read(row[0]), place.marker, now=place.t)
        sql = f"""WITH fits AS MATERIALIZED ({await _fits(conn, found)}),
            {items.remembering("SELECT id FROM fits")},
            remember AS (INSERT INTO viewer.follow_seen(follow,recording,key)
                SELECT %(follow)s,recording,key FROM fits ON CONFLICT DO NOTHING)
            SELECT ({_CHECK}),{items.DEFERRED}"""
        rows = await conn.execute(sql.encode(), found.params | {"follow": key})
        [(checksum, deferred)] = await rows.fetchall()
        if checksum != place.uid:
            raise Problem("stale", _STALE, 409)  # rollback the mark too
        await items.finish_remembering(conn, deferred)
    return JSONResponse({"marked": paging.stamp(place.t)})


async def remove(request: Request) -> JSONResponse:
    """Forget the follow's read position without removing any alert."""
    key = request.path_params["id"]
    async with tables(request.app.state.db.edit()) as conn:
        rows = await conn.execute(
            "SELECT alert IS NOT NULL FROM viewer.follow WHERE listed AND id=%s FOR UPDATE", (key,)
        )
        if row := await rows.fetchone():
            if row[0]:
                await conn.execute(
                    "UPDATE viewer.follow SET listed=false,marked=NULL WHERE id=%s", (key,)
                )
                await conn.execute("DELETE FROM viewer.follow_seen WHERE follow=%s", (key,))
            else:
                await conn.execute("DELETE FROM viewer.follow WHERE id=%s", (key,))
    return JSONResponse({})


routes = [
    Route("/follows", index),
    Route("/follows", follow, methods=["POST"]),
    Route("/follows/{id:uuid}", report),
    Route("/follows/{id:uuid}/seen", seen, methods=["POST"]),
    Route("/follows/{id:uuid}", remove, methods=["DELETE"]),
]
