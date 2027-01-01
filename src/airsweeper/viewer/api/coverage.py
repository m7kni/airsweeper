"""Search coverage, estimates and explicit requests for meaning search."""

from datetime import date
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer import civil, embedding, meaning, refresh, speech_status
from airsweeper.viewer.api.changes import body, tables
from airsweeper.viewer.api.items import _placeless
from airsweeper.viewer.api.search import _filter
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.query import Filter
from airsweeper.viewer.refresh import coverage as counts
from airsweeper.viewer.refresh import embedding_health

# Start at the active edits, not the history. The pair of short keys is indexed;
# confirm the full key before counting anything, including after a reload.
_EDITED = """edited AS MATERIALIZED (SELECT i.id AS item,i.recording,e.*
    FROM (SELECT DISTINCT item FROM viewer.edit WHERE item IS NOT NULL) d
    JOIN viewer.item i ON d.item=i.id JOIN recording r ON i.recording=r.uid
    CROSS JOIN LATERAL (SELECT id,t,uid,kind,protocol_id,encrypted,fields FROM event
        WHERE recording_id=r.id AND uid=left(i.key,32)::uuid AND event_key=i.key OFFSET 0) e)"""
_NAMES = """SELECT e.t::date AS day,'Name' AS field,'Edits' AS model,true AS ready,false AS failed,false AS waiting,max(n.at) AS updated
    FROM viewer.name n JOIN party p ON n.identity=p.scheme||'::'||p.value
    JOIN event_party ep ON ep.party_id=p.id
    CROSS JOIN LATERAL (SELECT id,t FROM event WHERE id=ep.event_id OFFSET 0) e GROUP BY e.id,e.t"""
_NAMED = """SELECT day,'Name','Edits',sum(items),sum(items),0,0,max(updated) FROM (
    SELECT a.recording,a.day,a.parties,a.items,max(n.at) updated FROM viewer.name n
    JOIN party p ON p.scheme=split_part(n.identity,'::',1) AND p.value=substr(n.identity,length(p.scheme)+3)
        AND n.identity=p.scheme||'::'||p.value
    CROSS JOIN LATERAL (SELECT * FROM viewer_derived.coverage_parties WHERE parties @> ARRAY[p.id] OFFSET 0) a
    JOIN valid v ON a.recording=v.recording GROUP BY a.recording,a.day,a.parties,a.items) z GROUP BY day"""


async def _fields(conn: AsyncConnection, summary: bool) -> list[dict[str, Any]]:
    # A missing field is a gap, not necessarily a job in the queue. The edit itself
    # is searchable straight away. Its new word row might still be waiting.
    extra = f"""{counts.words(edited=True)} AND NOT coalesce({counts.WORTH},false)
        UNION ALL SELECT e.t::date,initcap(d.kind),'Edits',true,false,false,max(d.at)
        FROM edited e JOIN viewer.edit d USING(item) WHERE d.kind IN ('note','tag','correction')
        GROUP BY e.id,e.t::date,d.kind"""
    stored = ""
    if summary:
        stored = f"""UNION ALL SELECT day,field,model,possible,ready,failed,waiting,updated
            FROM viewer_derived.coverage_field JOIN valid USING(recording)
            UNION ALL {_NAMED}"""
    else:
        extra += f" UNION ALL {_NAMES} UNION ALL {await counts.fields(conn, '')}"
    sql = f"""{await counts.current(conn)}, {_EDITED}, fields AS ({extra}), totals AS ({counts.COUNTS} {stored})
        SELECT day::text,field,model,sum(possible)::bigint possible,sum(ready)::bigint ready,
            sum(failed)::bigint failed,sum(waiting)::bigint waiting,max(updated)::text updated
        FROM totals GROUP BY day,field,model ORDER BY day DESC,field,model"""
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(sql.encode())
        rows = await cur.fetchall()
        for row in rows:
            row["model"] = _placeless(row["model"]) or "Unnamed model"
        return rows


_HEALTH_LIMIT = embedding_health.LIVE_LIMIT


def _document_coverage(possible: int, matched: int) -> dict[str, int | float | None]:
    return {
        "possible": possible,
        "matched": matched,
        "percent": round(100 * matched / possible, 1) if possible else None,
    }


async def _embedding_health(conn: AsyncConnection) -> dict[str, Any]:
    # Cap both inputs before joining. Each indexed lookup stops at its first hit:
    # repeated hearings do not multiply a vector, nor do multiple models multiply a document.
    # Hash order gives a stable slice when the archive exceeds the live count limit.
    limits = {"probe": _HEALTH_LIMIT + 1, "take": _HEALTH_LIMIT}
    row = await (
        await conn.execute(
            """WITH sample AS MATERIALIZED (
                SELECT text_hash FROM radio.embedding ORDER BY text_hash,model LIMIT %(probe)s)
            SELECT count(*),count(hit.found),(SELECT count(*) FROM sample)>%(take)s
            FROM (SELECT * FROM sample LIMIT %(take)s) v LEFT JOIN LATERAL (
                SELECT true AS found FROM radio.document d WHERE d.text_hash=v.text_hash LIMIT 1
            ) hit ON true""",
            limits,
        )
    ).fetchone()
    assert row is not None
    vectors, matched, vectors_sampled = row
    rows = await conn.execute(
        """WITH sample AS MATERIALIZED (
            SELECT text_hash,part FROM radio.document ORDER BY text_hash LIMIT %(probe)s),
        coverage AS (
            SELECT part,count(*) possible,count(hit.found) matched
            FROM (SELECT * FROM sample LIMIT %(take)s) d LEFT JOIN LATERAL (
                SELECT true AS found FROM radio.embedding v WHERE v.text_hash=d.text_hash LIMIT 1
            ) hit ON true GROUP BY part)
        SELECT kind,coalesce(possible,0),coalesce(matched,0),
            (SELECT count(*) FROM sample)>%(take)s
        FROM (VALUES ('message'),('transcript')) k(kind) LEFT JOIN coverage ON part=kind""",
        limits,
    )
    by_kind = await rows.fetchall()
    return {
        "matched": matched,
        "orphaned": vectors - matched,
        "vectors_sampled": vectors_sampled,
        "documents_sampled": by_kind[0][3],
        "documents": {
            kind: _document_coverage(possible, ready) for kind, possible, ready, _ in by_kind
        },
    }


def _exact_health(report: dict, *, health: bool) -> dict[str, Any]:
    totals = ("matched", "orphaned", "incompatible")
    models: list[dict[str, Any]] = [
        {
            "name": (_placeless(row["name"]) or "Unnamed model")
            if row["registered"]
            else "Unregistered model",
            "dimensions": row["dimensions"],
            **{key: row[key] for key in totals},
        }
        for row in report["models"]
    ]
    replica = {
        "as_of": report["as_of"],
        "models": [
            {
                "name": model["name"],
                "dimensions": model["dimensions"],
                "texts": sum(model[key] for key in totals),
            }
            for model, row in zip(models, report["models"], strict=True)
            if row["registered"]
        ],
    }
    if not health:
        return replica
    return {
        **replica,
        **{key: sum(model[key] for model in models) for key in totals},
        "health_as_of": report["as_of"],
        "model_health": models,
        "vectors_sampled": False,
        "documents_sampled": False,
        "documents": {
            kind: _document_coverage(*row[:2]) for kind, row in report["documents"].items()
        },
        "document_hashes": {
            kind: _document_coverage(*row[2:]) for kind, row in report["documents"].items()
        },
    }


async def _replica(conn: AsyncConnection, *, health: bool) -> dict[str, Any] | None:
    if (
        len(
            await refresh.existing(conn, "radio.budget", "radio.embedding_model", "radio.embedding")
        )
        != 3
    ):
        return None
    reserved = await (
        await conn.execute("SELECT tokens FROM budget WHERE day=current_date")
    ).fetchone()
    tokens = reserved[0] if reserved else 0
    report, pending = await embedding_health.published(conn)
    # Keep cheap live counts on small copies. For an archive, keep showing
    # the last complete count until the timer publishes another one.
    if report is not None and embedding_health.archive(report):
        return {"tokens": tokens, **_exact_health(report, health=health)}

    as_of = None
    if await (await conn.execute("SELECT 1 FROM embedding OFFSET 1000 LIMIT 1")).fetchone():
        stamp = await (
            await conn.execute("SELECT counted::text FROM viewer_derived.coverage_model LIMIT 1")
        ).fetchone()
        as_of = stamp[0] if stamp else "pending"
        totals = "viewer_derived.coverage_model"
    else:
        totals = "(SELECT model,count(*) texts FROM embedding GROUP BY model)"
    models = await conn.execute(
        f"""SELECT m.name,m.dimensions,coalesce(i.texts,0) FROM embedding_model m
        LEFT JOIN {totals} i ON i.model=m.id ORDER BY m.name,m.dimensions""".encode()
    )
    checks = await _embedding_health(conn) if health else {}
    if pending and (checks.get("vectors_sampled") or checks.get("documents_sampled")):
        checks["health_pending"] = True
    return {
        "as_of": as_of,
        "models": [
            {
                "name": _placeless(name) or "Unnamed model",
                "dimensions": dimensions,
                "texts": count if as_of != "pending" else None,
            }
            async for name, dimensions, count in models
        ],
        "tokens": tokens,
        **checks,
    }


async def coverage(request: Request) -> JSONResponse:
    """Show the gaps in text search and the cost of the next local batch."""
    async with tables(request.app.state.db.read()) as conn:
        # Compiling the field counts can take as long as the indexed reads.
        await conn.execute("SET LOCAL jit=off")
        options = await embedding.settings(conn, request.app.state.settings)
        status = await counts.status(conn)
        after = request.query_params.get("after", "")
        preview, _ = await meaning.plan(
            conn, options, status=status, scans=request.app.state.meaning_scans, after=after
        )
        rows = await _fields(conn, status["summary"])
        replica = await _replica(conn, health=not after)
        speech = await speech_status.project(conn)
    return JSONResponse(
        {
            **options,
            **status,
            "editable": bool(request.app.state.settings.edit_dsn),
            "preview": preview,
            "replica": replica,
            "rows": rows,
            "speech_queue": speech.counts(),
        }
    )


async def speech_progress(request: Request) -> JSONResponse:
    """Count shared speech work without loading word or meaning coverage."""
    async with tables(request.app.state.db.read()) as conn:
        speech = await speech_status.project(conn)
    return JSONResponse(speech.counts())


async def _hourly(request: Request, day: str) -> JSONResponse:
    zone = civil.read_zone(request.query_params.get("zone", "UTC"))
    try:
        chosen = date.fromisoformat(day)
        if chosen.isoformat() != day:
            raise ValueError
        edges = civil.hours(chosen, zone)
    except (ValueError, OverflowError) as error:
        raise Problem("bad_day", "Choose a date as YYYY-MM-DD.") from error
    async with tables(request.app.state.db.read()) as conn:
        status = await counts.status(conn)
        if status["loading"]:
            return JSONResponse({"loading": True})
        if status["summary"]:
            # Use the prepared UTC summary for whole hours. Only open its
            # timestamp arrays when a local edge cuts the UTC bucket in two.
            slices = """SELECT b.lo,b.hi,s.ready,CASE WHEN s.hour>=b.lo
                AND s.hour+interval '1 hour'<=b.hi THEN s.items ELSE (
                    SELECT count(*) FROM unnest(s.times) t WHERE t>=b.lo AND t<b.hi) END AS items
                FROM valid v CROSS JOIN LATERAL (
                    SELECT hour,ready,items,times FROM viewer_derived.coverage_gap
                    WHERE recording=v.recording AND hour>=date_trunc('hour',%(start)s,'UTC')
                        AND hour<%(end)s OFFSET 0) s
                JOIN bins b ON s.hour<b.hi AND s.hour+interval '1 hour'>b.lo"""
        else:
            slices = f"""SELECT bucket.lo,bucket.hi,{counts.TEXT} AS ready,count(*) AS items
                {counts.JOIN} JOIN bins bucket ON e.t>=bucket.lo AND e.t<bucket.hi
                WHERE e.kind IN ('message','call') AND e.t>=%(start)s AND e.t<%(end)s GROUP BY 1,2,3"""
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""{await counts.current(conn)}, bins AS (
                    SELECT * FROM unnest(%(lo)s::timestamptz[],%(hi)s::timestamptz[]) b(lo,hi)
                ), slices AS ({slices})
                SELECT to_char(lo AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS"Z"') AS start,
                    to_char(hi AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS"Z"') AS end,
                    coalesce(sum(items) FILTER(WHERE ready),0)::bigint ready,
                    coalesce(sum(items) FILTER(WHERE NOT ready),0)::bigint unready
                FROM slices WHERE items>0 GROUP BY lo,hi ORDER BY lo""".encode(),
                {"lo": edges[:-1], "hi": edges[1:], "start": edges[0], "end": edges[-1]},
            )
            return JSONResponse({"rows": await cur.fetchall()})


async def gaps(request: Request) -> JSONResponse:
    """How many messages and calls in this period have any searchable text?"""
    if "day" in request.query_params:
        return await _hourly(request, request.query_params["day"])
    period = Filter.read(dict(request.query_params))
    async with tables(request.app.state.db.read()) as conn:
        status = await counts.status(conn)
        if status["loading"]:
            return JSONResponse({"loading": True})
        if status["summary"]:
            sql = f"""{await counts.current(conn)}, span AS (SELECT coalesce(%(start)s::timestamptz,'-infinity') lo,
                coalesce(%(end)s::timestamptz,'infinity') hi), slices AS (
                SELECT ready,CASE WHEN hour>=lo AND hour+interval '1 hour'<=hi THEN items
                ELSE (SELECT count(*) FROM unnest(times) t WHERE t>=lo AND t<hi) END n
                FROM viewer_derived.coverage_gap JOIN valid USING(recording),span
                WHERE hour<hi AND hour+interval '1 hour'>lo)
                SELECT coalesce(sum(n),0)::bigint,coalesce(sum(n) FILTER(WHERE ready),0)::bigint FROM slices"""
        else:
            sql = f"""{await counts.current(conn)} SELECT count(*),count(*) FILTER(WHERE {counts.TEXT}) {counts.JOIN}
                WHERE e.kind IN ('message','call') AND (%(start)s::timestamptz IS NULL OR e.t>=%(start)s)
                AND (%(end)s::timestamptz IS NULL OR e.t<%(end)s)"""
        row = await (
            await conn.execute(sql.encode(), {"start": period.start, "end": period.end})
        ).fetchone()
        assert row is not None
    return JSONResponse({"possible": row[0], "ready": row[1]})


async def save(request: Request) -> JSONResponse:
    """Set the allowance, permitted types and consent. Send nothing."""
    asked = await body(request)
    # The old page promised local simulation. Its Save cannot give permission to send.
    if asked.get("enabled") and asked.get("server") is not True:
        raise Problem("off", "Reload coverage before enabling the embedding server.", 409)
    async with tables(request.app.state.db.edit()) as conn:
        await embedding.configure(conn, request.app.state.settings, asked)
    return JSONResponse({})


async def index(request: Request) -> JSONResponse:
    """Index the quoted batch, reserving its cost first."""
    return JSONResponse(
        {
            "indexed": await meaning.index(
                request.app.state.db,
                request.app.state.settings,
                (await body(request)).get("quote", ""),
                request.app.state.meaning_scans,
            )
        }
    )


async def query(request: Request) -> JSONResponse:
    """Reuse a cached query, or send new words when Search is pressed."""
    asked = await body(request)
    typed, read = _filter({"q": asked.get("q", ""), "zone": asked.get("zone", "")})
    given = Filter.read(asked.get("filter", {}))
    hybrid = asked.get("hybrid", True)
    if not isinstance(hybrid, bool):
        raise Problem("bad_mode", "Choose whether to include word matches.")
    combined = typed.join(given)
    result = await embedding.find(
        request.app.state.db,
        request.app.state.settings,
        typed,
        given,
        asked.get("send") is True,
        asked.get("after"),
        hybrid=hybrid,
        pages=request.app.state.meaning_pages,
    )
    return JSONResponse({**result, "read": read, "filter": combined.json(), "hybrid": hybrid})


routes = [
    Route("/coverage", coverage),
    Route("/coverage/gaps", gaps),
    Route("/coverage/speech", speech_progress),
    Route("/meaning/settings", save, methods=["POST"]),
    Route("/meaning/index", index, methods=["POST"]),
    Route("/meaning/query", query, methods=["POST"]),
]
