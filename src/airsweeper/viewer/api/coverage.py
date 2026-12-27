"""Search coverage, local estimates and explicit requests to the meaning stand-in."""

from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer import meaning, refresh
from airsweeper.viewer.api.changes import body, tables
from airsweeper.viewer.api.items import _placeless
from airsweeper.viewer.api.search import _filter
from airsweeper.viewer.query import Filter
from airsweeper.viewer.refresh import search_items

_JOIN = """FROM event e JOIN recording r ON e.recording_id=r.id
    LEFT JOIN viewer_derived.search_item s ON s.recording=r.uid AND s.uid=e.uid AND s.event=e.id AND s.t=e.t"""


async def _fields(conn: AsyncConnection) -> list[dict[str, Any]]:
    # A missing field is a gap, not necessarily a job in the queue. Count current edits
    # directly, as query.match does, not the refresh worker's possibly older copies.
    models = ""
    if len(await refresh.existing(conn, "radio.transcript", "radio.transcript_model")) == 2:
        models = f"""UNION ALL SELECT e.t::date,'Speech',m.model,
            t.state='done' AND strpos(s.transcript,t.text)>0,
            t.state='failed', t.state IS NULL OR (t.state='done' AND coalesce(strpos(s.transcript,t.text),0)=0),t.loaded
            {_JOIN} LEFT JOIN protocol p ON e.protocol_id=p.id
            CROSS JOIN LATERAL (SELECT model FROM transcript_model WHERE protocols IS NULL OR p.name=ANY(protocols)
                UNION SELECT model FROM transcript WHERE event_key=e.event_key) m
            LEFT JOIN transcript t ON e.event_key=t.event_key AND t.model=m.model
            WHERE e.kind='call' AND NOT e.encrypted"""
    sql = f"""WITH worth AS ({search_items._WORTH} UNION {search_items._EDITED}), fields AS (
        SELECT e.t::date AS day,v.field,'Words' AS model,v.ready,
            l.failed IS NOT NULL AND s.id IS NULL AS failed,
            l.failed IS NULL AND s.id IS NULL AS waiting,l.at AS updated
        {_JOIN} LEFT JOIN viewer_derived.loaded l ON l.recording=r.uid AND l.step='search'
        CROSS JOIN LATERAL (VALUES
            ('Message',e.kind='message' AND NOT e.encrypted,s.text<>''),
            ('Transcript',e.kind='call' AND NOT e.encrypted,s.transcript<>''),
            ('Type',e.protocol_id IS NOT NULL,s.title<>''),
            ('Place',true,s.place<>''),('Identity',true,cardinality(s.identities)>0)
        ) v(field,possible,ready) WHERE v.possible AND e.id IN (SELECT id FROM worth)
        UNION ALL SELECT e.t::date,initcap(d.kind),'Edits',true,false,false,max(d.at)
        FROM viewer.edit d JOIN viewer.item i ON d.item=i.id JOIN recording r ON i.recording=r.uid
        JOIN event e ON e.recording_id=r.id AND i.key=e.event_key
        WHERE d.kind IN ('note','tag','correction') GROUP BY e.id,d.kind
        UNION ALL SELECT e.t::date,'Name','Edits',true,false,false,max(n.at)
        FROM viewer.name n JOIN party p ON n.identity=p.scheme||'::'||p.value
        JOIN event_party ep ON ep.party_id=p.id JOIN event e ON ep.event_id=e.id GROUP BY e.id
        {models})
        SELECT day::text,field,model,count(*) possible,count(*) FILTER(WHERE ready) ready,
            count(*) FILTER(WHERE failed) failed,count(*) FILTER(WHERE waiting) waiting,
            max(updated)::text updated FROM fields GROUP BY day,field,model ORDER BY day DESC,field,model"""
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(sql.encode())
        rows = await cur.fetchall()
        for row in rows:
            row["model"] = _placeless(row["model"]) or "Unnamed model"
        return rows


async def coverage(request: Request) -> JSONResponse:
    """Show the gaps in text search and the cost of the next local batch."""
    async with tables(request.app.state.db.read()) as conn:
        options = await meaning.settings(conn)
        preview, _ = await meaning.plan(conn, options)
        rows = await _fields(conn)
        replica = None
        if (
            len(
                await refresh.existing(
                    conn, "radio.budget", "radio.embedding_model", "radio.embedding"
                )
            )
            == 3
        ):
            models = await conn.execute("""SELECT m.name,m.dimensions,count(i.model) FROM embedding_model m
                LEFT JOIN embedding i ON i.model=m.id GROUP BY m.id ORDER BY m.name,m.dimensions""")
            reserved = await (
                await conn.execute("SELECT tokens FROM budget WHERE day=current_date")
            ).fetchone()
            replica = {
                "models": [
                    {
                        "name": _placeless(name) or "Unnamed model",
                        "dimensions": dimensions,
                        "texts": count,
                    }
                    async for name, dimensions, count in models
                ],
                "tokens": reserved[0] if reserved else 0,
            }
    return JSONResponse(
        {
            **options,
            "editable": bool(request.app.state.settings.edit_dsn),
            "preview": preview,
            "replica": replica,
            "rows": rows,
        }
    )


async def gaps(request: Request) -> JSONResponse:
    """How many messages and calls in this period have any searchable text?"""
    period = Filter.read(dict(request.query_params))
    async with tables(request.app.state.db.read()) as conn:
        row = await (
            await conn.execute(
                f"""SELECT count(*),count(*) FILTER(WHERE NOT e.encrypted AND
            CASE WHEN e.kind='call' THEN s.transcript<>'' ELSE s.text<>'' END) {_JOIN}
            WHERE e.kind IN ('message','call') AND (%(start)s::timestamptz IS NULL OR e.t>=%(start)s)
            AND (%(end)s::timestamptz IS NULL OR e.t<%(end)s)""",
                {"start": period.start, "end": period.end},
            )
        ).fetchone()
        assert row is not None
    return JSONResponse({"possible": row[0], "ready": row[1]})


async def save(request: Request) -> JSONResponse:
    """Set the allowance, permitted types and consent. Send nothing."""
    asked = await body(request)
    async with tables(request.app.state.db.edit()) as conn:
        await meaning.configure(conn, asked)
    return JSONResponse({})


async def index(request: Request) -> JSONResponse:
    """Index the quoted batch, reserving its cost first."""
    return JSONResponse(
        {
            "indexed": await meaning.index(
                request.app.state.db, (await body(request)).get("quote", "")
            )
        }
    )


async def query(request: Request) -> JSONResponse:
    """Preview the query locally, or send the words on explicit confirmation."""
    asked = await body(request)
    typed, _ = _filter({"q": asked.get("q", ""), "zone": asked.get("zone", "")})
    given = Filter.read(asked.get("filter", {}))
    return JSONResponse(
        await meaning.find(request.app.state.db, typed, given, asked.get("send") is True)
    )


routes = [
    Route("/coverage", coverage),
    Route("/coverage/gaps", gaps),
    Route("/meaning/settings", save, methods=["POST"]),
    Route("/meaning/index", index, methods=["POST"]),
    Route("/meaning/query", query, methods=["POST"]),
]
