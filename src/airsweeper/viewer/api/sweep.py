"""Read one immutable survey at a time. Compare events only by exact frequency."""

from typing import Any
from uuid import UUID

from psycopg import AsyncConnection
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.listen_metadata import unconfirmed_sensor
from airsweeper.viewer import refresh
from airsweeper.viewer.api.changes import _number
from airsweeper.viewer.api.summary import _hertz, _open, _rows
from airsweeper.viewer.errors import Problem

_PAGE = 50
_SIGNAL = """key::text,scan,additional,hz,width_hz,type,band,confidence,method,checked,
    first_t,last_t,heard,covered,duty,levels"""
_KINDS = {
    "mesh": "lora|mesh",
    "digital": "dmr|tetra|nxdn|fusion|dpmr|d-star|p25",
    "data": "baud|pager|pocsag|flex|zigbee|x3d|hopper|lora|mesh|aprs",
    "home": "on-off|short-range|heating|x3d|zigbee|remote|sensor",
    "analogue": "analogue|voice|airband",
    "carrier": "carrier",
}
_SCANS = {
    "both": "(scan='main' OR additional)",
    "main": "scan='main'",
    "sensitive": "scan='sensitive'",
    "new": "additional",
    "compare": "true",
}
_SORT = {
    "frequency": "hz",
    "type": "type",
    "confidence": "array_position(ARRAY['decoded','measured','likely','unknown'],confidence)",
    "method": "method",
    "check": "checked",
    "band": "band",
    "a": "(levels->>%(a)s::text)::real",
    "b": "(levels->>%(b)s::text)::real",
    "difference": "(levels->>%(a)s::text)::real - (levels->>%(b)s::text)::real",
    "share": "heard::real/covered",
    "duty": "duty",
    "width": "width_hz",
    "first": "first_t",
    "last": "last_t",
}


async def overview(request: Request) -> JSONResponse:
    """Band cells for a saved snapshot or the latest sweep. Null means no import."""
    wanted = request.query_params.get("snapshot")
    try:
        key = UUID(wanted) if wanted is not None else None
    except ValueError as error:
        raise Problem("bad_snapshot", "Choose a saved sweep.") from error
    async with _open(request) as conn:
        if await refresh.existing(conn, "viewer_derived.sweep"):
            rows = await _rows(
                conn,
                """SELECT id::text,imported,low_hz,cell_hz,radios,
                main_visits,sensitive_visits,main,sensitive,additional FROM viewer_derived.sweep
                WHERE (%(id)s::uuid IS NULL OR id=%(id)s)
                ORDER BY coalesce(republished,imported) DESC,id LIMIT 1""",
                {"id": key},
            )
            if rows:
                cells = await _rows(
                    conn,
                    """SELECT cell,trace,markers FROM viewer_derived.sweep_cell
                    WHERE sweep=%(id)s ORDER BY cell LIMIT 512""",
                    rows[0],
                )
                return JSONResponse({"snapshot": rows[0], "cells": cells})
    if key:
        raise Problem("gone", "This sweep has been removed. Open the latest sweep.", 404)
    return JSONResponse({"snapshot": None, "cells": []})


async def _params(request: Request, conn: AsyncConnection) -> dict[str, Any]:
    key = request.path_params["snapshot"]
    data = await (
        await conn.execute("SELECT radios FROM viewer_derived.sweep WHERE id=%s", (key,))
    ).fetchone()
    if not data:
        raise Problem("gone", "This sweep has been removed. Reload to see the latest.", 404)
    radios = data[0]
    a = request.query_params.get("a", radios[0])
    b = request.query_params.get("b", next((r for r in radios if r != a), ""))
    if (
        a not in radios
        or (len(radios) > 1 and b not in radios)
        or (b and b == a)
        or (len(radios) == 1 and b)
    ):
        raise Problem("bad_pair", "Choose two different radios from this sweep.")
    return {
        "id": key,
        "a": a,
        "b": b,
        "offset": _number(
            request, "after" if "after" in request.query_params else "offset", 0, 100000
        ),
        "limit": _PAGE + 1,
    }


def _page(name: str, rows: list, values: dict, **extra: Any) -> JSONResponse:
    after = values["offset"] + _PAGE if len(rows) > _PAGE else None
    return JSONResponse({name: rows[:_PAGE], "after": after, "next": after, **extra})


def _filters(request: Request, values: dict) -> str:
    q = request.query_params
    scan = q.get("scan", "both")
    kind = q.get("kind")
    if scan not in _SCANS or (kind and kind not in _KINDS):
        raise Problem("bad_filter", "Choose a scan and kind from the list.")
    terms = ["sweep=%(id)s", _SCANS[scan]]
    if not (q.get("hidden") == "show" or q.get("confidence") == "unknown" or kind == "carrier"):
        terms.append("NOT hidden")
    if kind:
        terms.append("type ~* %(pattern)s")
        values["pattern"] = _KINDS[kind]
    for name in ("confidence", "type", "checked"):
        if q.get(name):
            if name == "checked" and q[name] == "missing":
                terms.append("checked IS NULL")
            else:
                terms.append(f"{name}=%({name})s")
                values[name] = q[name]
    if radio := q.get("radio"):
        if radio == "several":
            terms.append("(SELECT count(*) FROM jsonb_object_keys(levels))>1")
        elif radio.startswith("only:"):
            terms.append("levels ? %(radio)s AND levels - %(radio)s::text = '{}'::jsonb")
            values["radio"] = radio[5:]
        else:
            raise Problem("bad_filter", "Choose one radio only or several.")
    if text := q.get("q", "").strip():
        if len(text) > 100:
            raise Problem("bad_filter", "Use up to 100 characters.")
        terms.append("""strpos(lower(concat_ws(' ',type,method,band,
            to_char(hz/1000000.0,'FM9999999990.000000'))),lower(%(q)s))>0""")
        values["q"] = text
    for name, op in (("low", ">="), ("high", "<"), ("hz", "=")):
        if (f := _hertz(request, name)) is not None:
            terms.append(f"hz{op}%({name})s")
            values[name] = f
    return " AND ".join(terms)


async def _uncertainty(conn: AsyncConnection, snapshot: str, signals: list[dict[str, Any]]) -> None:
    """Read warnings for the selected signals' merged identifications."""
    if not signals:
        return
    by_key = {row["key"]: row for row in signals}
    # Only snapshots without the merged dispute flag fall back to individual readings.
    for reading in await _rows(
        conn,
        """SELECT o.signal::text AS key,
            coalesce(bool_or((o.detail->>'signal_disputed')::boolean),
                bool_or((o.detail->>'disputed')::boolean) FILTER (
                    WHERE o.detail->>'type'=s.type AND o.detail->>'certainty'=s.confidence),
                false) AS disputed,
            coalesce(bool_or((o.detail->>'capped')::boolean) FILTER (
                WHERE s.confidence='likely' AND o.detail->>'type'=s.type
                    AND o.detail->>'certainty'=s.confidence),false) AS capped,
            min(o.detail->>'doubt') AS suspect,
            min(o.detail->>'hint') FILTER (WHERE s.confidence='unknown') AS hint
        FROM viewer_derived.sweep_observation o JOIN viewer_derived.sweep_signal s
            ON (s.sweep,s.key)=(o.sweep,o.signal)
        WHERE o.sweep=%(id)s AND o.signal=ANY(%(keys)s::uuid[]) AND NOT o.inside
            AND o.detail IS NOT NULL
        GROUP BY o.signal""",
        {"id": snapshot, "keys": list(by_key)},
    ):
        by_key[reading.pop("key")].update(reading)


async def signals(request: Request) -> JSONResponse:
    """Filter merged signals. Both counts only the additional sensitive results."""
    sort = request.query_params.get("sort", "-last")
    expression = _SORT.get(sort.removeprefix("-"))
    if not expression:
        raise Problem("bad_sort", "Choose a signal column to sort by.")
    direction = "DESC" if sort.startswith("-") else "ASC"
    async with _open(request) as conn:
        values = await _params(request, conn)
        where = _filters(request, values)
        rows = await _rows(
            conn,
            f"""SELECT {_SIGNAL} FROM viewer_derived.sweep_signal
            WHERE {where} ORDER BY {expression} {direction} NULLS LAST,key
            LIMIT %(limit)s OFFSET %(offset)s""",
            values,
        )
        await _uncertainty(conn, values["id"], rows[:_PAGE])
    return _page("signals", rows, values)


async def history(request: Request) -> JSONResponse:
    """One signal, visits newest first and the nearest six neighbours on either side."""
    async with _open(request) as conn:
        values = await _params(request, conn)
        values["key"] = request.path_params["key"]
        signals = await _rows(
            conn,
            f"""SELECT {_SIGNAL} FROM viewer_derived.sweep_signal
            WHERE sweep=%(id)s AND key=%(key)s""",
            values,
        )
        if not signals:
            raise Problem("gone", "There is no such signal in this sweep.", 404)
        await _uncertainty(conn, values["id"], signals)
        values["hz"] = signals[0]["hz"]
        near = """SELECT key::text,scan,hz,type,confidence FROM viewer_derived.sweep_signal
            WHERE sweep=%(id)s AND key<>%(key)s AND hz BETWEEN %(hz)s::bigint-150000 AND %(hz)s::bigint+150000"""
        neighbours = await _rows(
            conn,
            f"""({near} AND hz<%(hz)s ORDER BY hz DESC,key DESC LIMIT 6)
            UNION ALL ({near} AND hz>=%(hz)s ORDER BY hz,key LIMIT 6) ORDER BY hz,key""",
            values,
        )
        rows = await _rows(
            conn,
            """SELECT at,radio,stage,seconds,hz,level_db,duty,width_hz,
            gain,snr_db,type,confidence,recording FROM viewer_derived.sweep_hearing
            WHERE sweep=%(id)s AND signal=%(key)s ORDER BY at DESC,visit
            LIMIT %(limit)s OFFSET %(offset)s""",
            values,
        )
    return _page("visits", rows, values, signal=signals[0], neighbours=neighbours)


async def quiet(request: Request) -> JSONResponse:
    """Saved limits and faint peaks by tuning. An absent report is not silence."""
    async with _open(request) as conn:
        values = await _params(request, conn)
        rows = await _rows(
            conn,
            """SELECT centre_hz,radio,rate_hz,usable_hz,report
            FROM viewer_derived.sweep_quiet WHERE sweep=%(id)s
            ORDER BY centre_hz,radio,rate_hz,usable_hz LIMIT %(limit)s OFFSET %(offset)s""",
            values,
        )
    return _page("quiet", rows, values)


async def observations(request: Request) -> JSONResponse:
    """Page by catalogue observation number within this immutable snapshot."""
    after = request.query_params.get("after", "0")
    if not after.isascii() or not after.isdigit() or len(after) > 19 or int(after) >= 2**63:
        raise Problem("bad_number", "Choose a valid observation number.")
    async with _open(request) as conn:
        rows = await _rows(
            conn,
            """SELECT o.observation::text,o.recording,p.start_t AS at,p.radio,o.detail
            FROM viewer_derived.sweep_observation o JOIN viewer_derived.sweep_plan p
            ON (p.sweep,p.position)=(o.sweep,o.recording)
            WHERE o.sweep=%(snapshot)s AND o.signal=%(key)s AND o.observation>%(after)s
                AND o.detail IS NOT NULL
            ORDER BY o.observation LIMIT %(limit)s""",
            {**request.path_params, "after": int(after), "limit": _PAGE + 1},
        )
    return JSONResponse(
        {
            "observations": rows[:_PAGE],
            "after": rows[_PAGE - 1]["observation"] if len(rows) > _PAGE else None,
        }
    )


async def plan(request: Request) -> JSONResponse:
    """Planned and analysed visits per receiver and tuning, in plan order."""
    async with _open(request) as conn:
        values = await _params(request, conn)
        rows = await _rows(
            conn,
            """SELECT centre_hz,radio,stage,start_t,seconds,lost,planned,done
            FROM viewer_derived.sweep_plan WHERE sweep=%(id)s ORDER BY position
            LIMIT %(limit)s OFFSET %(offset)s""",
            values,
        )
    return _page("plan", rows, values)


async def outcomes(request: Request) -> JSONResponse:
    """Detector results for one recorded slice in sweep plan order."""
    position = _number(request, "slice", 1, 100001)
    async with _open(request) as conn:
        values = {"id": request.path_params["snapshot"], "position": position}
        plan = await _rows(
            conn,
            """SELECT position,centre_hz,radio,start_t,not_examined,
            (SELECT max(position) FROM viewer_derived.sweep_plan WHERE sweep=%(id)s) AS total
            FROM viewer_derived.sweep_plan WHERE sweep=%(id)s AND position=%(position)s""",
            values,
        )
        if not plan:
            raise Problem("gone", "This slice was not saved in the sweep.", 404)
        rows = await _rows(
            conn,
            """SELECT detector,stage,state,count,fault FROM viewer_derived.sweep_outcome
            WHERE sweep=%(id)s AND position=%(position)s
            ORDER BY array_position(ARRAY['failed','disabled','ran','not examined'],state),
            count DESC,detector""",
            values,
        )
    return JSONResponse({**plan[0], "outcomes": rows})


async def compare(request: Request) -> JSONResponse:
    """First receiver minus second in dB across comparable bins of each tuning."""
    async with _open(request) as conn:
        values = await _params(request, conn)
        rows = await _rows(
            conn,
            """SELECT centre_hz,bins,
            CASE WHEN a=%(a)s THEN difference_db ELSE -difference_db END AS difference_db
            FROM viewer_derived.sweep_pair WHERE sweep=%(id)s AND
            ((a=%(a)s AND b=%(b)s) OR (a=%(b)s AND b=%(a)s))
            ORDER BY centre_hz LIMIT %(limit)s OFFSET %(offset)s""",
            values,
        )
    return _page("comparison", rows, values)


async def growth(request: Request) -> JSONResponse:
    """Cumulative first hearings across both scans, in at most 200 time bins."""
    async with _open(request) as conn:
        values = await _params(request, conn)
        rows = await _rows(
            conn,
            """WITH dated AS (
            SELECT first_t,min(first_t) OVER () AS start,max(first_t) OVER () AS finish
            FROM viewer_derived.sweep_signal WHERE sweep=%(id)s AND (scan='main' OR additional)
            AND first_t IS NOT NULL)
            SELECT max(first_t) AS at,sum(count(*)) OVER (ORDER BY max(first_t))::int AS finds
            FROM dated GROUP BY least(199,floor(200*extract(epoch FROM first_t-start)/
                nullif(extract(epoch FROM finish-start),0))) ORDER BY at LIMIT 200""",
            values,
        )
    return JSONResponse({"growth": rows})


async def events(request: Request) -> JSONResponse:
    """Latest individual events at an exact frequency, including each decoder check."""
    hz = _hertz(request, "hz")
    if hz is None:
        raise Problem("bad_number", "Choose a frequency in hertz.")
    async with _open(request) as conn:
        rows = await _rows(
            conn,
            """WITH hits AS MATERIALIZED (
            SELECT t,kind,checked,protocol_id,recording_id,level_db,bandwidth_hz,
                coalesce(fields#>>'{decoded,certainty}',fields->>'certainty') AS certainty
            FROM radio.event WHERE freq_hz=%(hz)s ORDER BY t DESC LIMIT 21)
            SELECT h.t,h.kind,h.checked,p.name AS type,r.radio,h.level_db,h.bandwidth_hz,h.certainty
            FROM hits h JOIN radio.recording r ON r.id=h.recording_id
            LEFT JOIN radio.protocol p ON p.id=h.protocol_id ORDER BY h.t DESC""",
            {"hz": hz},
        )
    for row in rows:
        if unconfirmed_sensor(row["type"], row):
            row["unconfirmed"] = True
        del row["certainty"]
    return JSONResponse({"events": rows[:20], "more": len(rows) > 20})


routes = [
    Route("/sweep", overview),
    Route("/sweep/events", events),
    Route("/sweep/{snapshot:uuid}/signals", signals),
    Route("/sweep/{snapshot:uuid}/signals/{key:uuid}", history),
    Route("/sweep/{snapshot:uuid}/quiet", quiet),
    Route("/sweep/{snapshot:uuid}/signals/{key:uuid}/observations", observations),
    Route("/sweep/{snapshot:uuid}/plan", plan),
    Route("/sweep/{snapshot:uuid}/outcomes", outcomes),
    Route("/sweep/{snapshot:uuid}/compare", compare),
    Route("/sweep/{snapshot:uuid}/growth", growth),
]
