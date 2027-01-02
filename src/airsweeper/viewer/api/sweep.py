"""Read one immutable survey at a time. Compare events only by exact frequency."""

from typing import Any
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper import taxonomy
from airsweeper.listen_metadata import unconfirmed_sensor
from airsweeper.viewer import refresh
from airsweeper.viewer.api.changes import _number
from airsweeper.viewer.api.summary import _hertz, _open, _rows
from airsweeper.viewer.errors import Problem

_PAGE = 50
_SNAPSHOT = (
    "id::text,imported,low_hz,cell_hz,radios,main_visits,sensitive_visits,main,sensitive,additional"
)
_STATES = {"found", "ran", "failed", "disabled", "not examined"}
_FAULTS = {"timeout", "missing tool", "tool failure", "other", "multiple"}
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


def _snapshot_key(wanted: str | None) -> UUID | None:
    try:
        return UUID(wanted) if wanted is not None else None
    except ValueError as error:
        raise Problem("bad_snapshot", "Choose a saved sweep.") from error


def _paging(request: Request, maximum: int = 100_000) -> dict[str, int]:
    return {
        "offset": _number(
            request, "after" if "after" in request.query_params else "offset", 0, maximum
        ),
        "limit": _PAGE + 1,
    }


def _order(request: Request, choices: dict[str, str], default: str, tie: str) -> str:
    sort = request.query_params.get("sort", default)
    expression = choices.get(sort.removeprefix("-"))
    if expression is None:
        raise Problem("bad_sort", "Choose a column to sort by.")
    direction = "DESC" if sort.startswith("-") else "ASC"
    return f"{expression} {direction} NULLS LAST,{tie}"


async def overview(request: Request) -> JSONResponse:
    """Band cells for a saved snapshot or the latest sweep. Null means no import."""
    key = _snapshot_key(request.query_params.get("snapshot"))
    async with _open(request) as conn:
        if await refresh.existing(conn, "viewer_derived.sweep"):
            rows = await _rows(
                conn,
                f"""SELECT {_SNAPSHOT} FROM viewer_derived.sweep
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


async def _radios(conn: AsyncConnection, key: UUID) -> list[str]:
    data = await (
        await conn.execute("SELECT radios FROM viewer_derived.sweep WHERE id=%s", (key,))
    ).fetchone()
    if not data:
        raise Problem("gone", "This sweep has been removed. Reload to see the latest.", 404)
    return data[0]


async def _params(request: Request, conn: AsyncConnection) -> dict[str, Any]:
    key = request.path_params["snapshot"]
    radios = await _radios(conn, key)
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
        **_paging(request),
    }


def _page(name: str, rows: list, values: dict, **extra: Any) -> JSONResponse:
    after = values["offset"] + _PAGE if len(rows) > _PAGE else None
    return JSONResponse({name: rows[:_PAGE], "after": after, "next": after, **extra})


async def snapshots(request: Request) -> JSONResponse:
    """List saved survey snapshots, most recently published first."""
    values = _paging(request)
    async with _open(request) as conn:
        rows = (
            await _rows(
                conn,
                f"""SELECT {_SNAPSHOT} FROM viewer_derived.sweep
                ORDER BY coalesce(republished,imported) DESC,sweep.id LIMIT %(limit)s OFFSET %(offset)s""",
                values,
            )
            if await refresh.existing(conn, "viewer_derived.sweep")
            else []
        )
    return _page("snapshots", rows, values)


async def snapshot_diff(request: Request) -> JSONResponse:
    """Compare two snapshots by exact frequency and stored type, not by signal identity."""
    current = request.path_params["snapshot"]
    baseline = _snapshot_key(request.query_params.get("baseline"))
    if baseline is None or current == baseline:
        raise Problem("bad_snapshot", "Choose two different saved sweeps.")
    values = {**_paging(request, 200_000), "current": current, "baseline": baseline}
    async with _open(request) as conn:
        await _radios(conn, current)
        await _radios(conn, baseline)
        # Compare the visible combined scan. Multiple rows with the same key do
        # not give an unambiguous pair for power or occupancy.
        rows = await _rows(
            conn,
            """WITH signal_keys AS MATERIALIZED (
                SELECT sweep,hz,type,count(*) AS n,min(position) AS position
                FROM viewer_derived.sweep_signal
                WHERE sweep IN (%(current)s,%(baseline)s) AND (scan='main' OR additional) AND NOT hidden
                GROUP BY sweep,hz,type
            ), paired AS (
                SELECT hz,type,b.n AS before_count,a.n AS after_count,
                    b.position AS before_pos,a.position AS after_pos
                FROM (SELECT * FROM signal_keys WHERE sweep=%(baseline)s) b
                FULL JOIN (SELECT * FROM signal_keys WHERE sweep=%(current)s) a USING(hz,type)
            ), measured AS (
                SELECT p.hz,p.type,coalesce(before_count,0) AS before_count,
                    coalesce(after_count,0) AS after_count,
                    CASE WHEN before_count IS NULL THEN 'new'
                         WHEN after_count IS NULL THEN 'vanished' ELSE 'shifted' END AS change,
                    common.radio,common.power_delta_db,
                    a.duty::float8*a.heard/a.covered - b.duty::float8*b.heard/b.covered AS occupancy_delta
                FROM paired p
                LEFT JOIN viewer_derived.sweep_signal b
                    ON (b.sweep,b.position)=(%(baseline)s,p.before_pos) AND before_count=1 AND after_count=1
                LEFT JOIN viewer_derived.sweep_signal a
                    ON (a.sweep,a.position)=(%(current)s,p.after_pos) AND before_count=1 AND after_count=1
                LEFT JOIN LATERAL (
                    SELECT l.key AS radio,(a.levels->>l.key)::float8 - l.value::float8 AS power_delta_db
                    FROM jsonb_each_text(b.levels) l
                    WHERE l.value IS NOT NULL AND a.levels->>l.key IS NOT NULL
                    ORDER BY greatest(l.value::float8,(a.levels->>l.key)::float8) DESC,l.key
                    LIMIT 1
                ) common ON true
            ) SELECT * FROM measured
            WHERE change<>'shifted' OR power_delta_db<>0 OR occupancy_delta<>0
            ORDER BY hz,type LIMIT %(limit)s OFFSET %(offset)s""",
            values,
        )
    return _page("changes", rows, values)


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
    """Read warnings and rival names for the selected signals' merged identifications."""
    if not signals:
        return
    by_key = {row["key"]: row for row in signals}
    for row in by_key.values():
        row["rivals"] = []
        row["possible_overload"] = False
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
            coalesce(bool_and(coalesce((o.detail->>'possible_overload')::boolean,false)),false)
                AS possible_overload,
            min(o.detail->>'doubt') AS suspect,
            min(o.detail->>'hint') FILTER (WHERE s.confidence='unknown') AS hint
        FROM viewer_derived.sweep_observation o JOIN viewer_derived.sweep_signal s
            ON (s.sweep,s.key)=(o.sweep,o.signal)
        WHERE o.sweep=%(id)s AND o.signal=ANY(%(keys)s::uuid[]) AND NOT o.inside
        GROUP BY o.signal
        HAVING bool_or(o.detail IS NOT NULL)""",
        {"id": snapshot, "keys": list(by_key)},
    ):
        by_key[reading.pop("key")].update(reading)
    disputed = [key for key, row in by_key.items() if row.get("disputed")]
    if not disputed:
        return
    # A settings name stands in for its parent, so carry the parent's rank and
    # evidence certainty as the merger does. Labels absent from this map keep
    # their own rank, which keeps older snapshots readable.
    known = taxonomy.load()
    settings_parents = {
        spec.label: {
            "parent": known[spec.parent].label,
            "cap": 1 if known.experimental(spec.parent) else 3,
        }
        for spec in known.values()
        if spec.settings and spec.parent and spec.parent in known
    }
    wide_types = {
        spec.label: {"kind": spec.kind, "general": spec.general, "told_by": spec.told_by}
        for spec in known.values()
        if spec.wide
    }
    related = {
        known[key].label: sorted(
            {known[other].label for other in known if known.related(other, key)}
            - {known[key].label}
        )
        for key in known
    }
    # Competing names come from tied visits and disputed readings at the winning
    # rank. Weaker or superseded visits keep their own warnings only.
    for reading in await _rows(
        conn,
        """WITH base AS (
            SELECT o.signal::text AS key,o.recording,o.detail,
                (o.detail->>'disputed')::boolean AS disputed,
                o.detail->>'type' AS type,
                CASE o.detail->>'certainty' WHEN 'decoded' THEN 3 WHEN 'measured' THEN 2
                    WHEN 'likely' THEN 1 ELSE 0 END AS sure,
                s.type AS winner,
                %(types)s::jsonb -> (o.detail->>'type') AS meta
            FROM viewer_derived.sweep_observation o JOIN viewer_derived.sweep_signal s
                ON (s.sweep,s.key)=(o.sweep,o.signal)
            WHERE o.sweep=%(id)s AND o.signal=ANY(%(keys)s::uuid[]) AND NOT o.inside
                AND o.detail IS NOT NULL
        ), readings AS (
            SELECT key,recording,detail,disputed,type,sure,winner,
                meta->>'parent' AS parent,
                CASE WHEN meta->>'parent' IS NOT NULL THEN
                    greatest(sure,least(coalesce((
                        SELECT max(CASE f->>'certainty' WHEN 'decoded' THEN 3
                            WHEN 'measured' THEN 2 WHEN 'likely' THEN 1 ELSE 0 END)
                        FROM jsonb_array_elements(coalesce(detail->'findings','[]'::jsonb)) f
                        WHERE f->>'type'=meta->>'parent' AND f->>'certainty' IS NOT NULL
                    ),0),coalesce((meta->>'cap')::int,3)))
                END AS parent_sure
            FROM base
        ), heard AS (
            SELECT key,type,sure,recording FROM readings WHERE type IS NOT NULL
            UNION ALL
            SELECT key,parent,parent_sure,recording FROM readings
            WHERE parent IS NOT NULL AND parent_sure IS NOT NULL
        ), visits AS (
            SELECT key,type,max(sure) AS sure,count(DISTINCT recording) AS visits
            FROM heard GROUP BY key,type
        ), top AS (
            SELECT key,max(sure) AS sure FROM visits GROUP BY key
        ), champions AS (
            SELECT v.key,max(v.visits) AS visits
            FROM visits v JOIN top t ON (t.key,t.sure)=(v.key,v.sure)
            WHERE NOT (%(types)s::jsonb ? v.type)
            GROUP BY v.key
        ), winners AS (
            SELECT key,winner AS shown,
                CASE WHEN (%(types)s::jsonb -> winner) ->> 'parent' IS NOT NULL
                    THEN (%(types)s::jsonb -> winner) ->> 'parent' ELSE winner END AS rank_winner
            FROM (SELECT DISTINCT key,winner FROM readings) w
        ), tied AS (
            SELECT v.key AS key,v.type AS type
            FROM visits v JOIN top t ON (t.key,t.sure)=(v.key,v.sure)
            JOIN champions c ON (c.key,c.visits)=(v.key,v.visits)
            WHERE NOT (%(types)s::jsonb ? v.type)
        ), candidates AS (
            SELECT t.key,t.type,%(wide)s::jsonb -> t.type AS meta
            FROM tied t
        ), exact_bases AS (
            SELECT DISTINCT key,meta->>'told_by' AS basis
            FROM candidates
            WHERE meta IS NOT NULL AND meta->>'kind'='signal'
                AND coalesce((meta->>'general')::boolean,false)=false
                AND coalesce(meta->>'told_by','')<>''
        ), rivals AS (
            SELECT c.key,c.type AS rival
            FROM candidates c JOIN winners w ON w.key=c.key
            WHERE c.type<>w.rank_winner
                AND NOT (c.meta IS NOT NULL
                    AND coalesce((c.meta->>'general')::boolean,false)
                    AND coalesce(c.meta->>'told_by','')<>''
                    AND EXISTS (
                        SELECT 1 FROM exact_bases e
                        WHERE e.key=c.key AND e.basis=c.meta->>'told_by'
                    ))
            UNION
            SELECT r.key,value AS rival
            FROM readings r JOIN top t ON t.key=r.key JOIN winners w ON w.key=r.key
            CROSS JOIN LATERAL jsonb_array_elements_text(
                CASE WHEN r.disputed AND (
                    (r.type=w.rank_winner AND r.sure=t.sure)
                    OR (r.parent=w.rank_winner AND r.parent_sure=t.sure)
                ) THEN coalesce(r.detail->'rivals','[]'::jsonb) ELSE '[]'::jsonb END
            ) AS value
        )
        SELECT r.key,array_agg(DISTINCT r.rival ORDER BY r.rival) AS rivals
        FROM rivals r JOIN winners w ON w.key=r.key
        WHERE r.rival IS NOT NULL AND r.rival<>''
            AND r.rival<>w.shown AND r.rival<>w.rank_winner
            AND NOT coalesce((%(related)s::jsonb -> w.rank_winner) ? r.rival, false)
        GROUP BY r.key""",
        {
            "id": snapshot,
            "keys": disputed,
            "types": Jsonb(settings_parents),
            "wide": Jsonb(wide_types),
            "related": Jsonb(related),
        },
    ):
        by_key[reading.pop("key")]["rivals"] = reading["rivals"]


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
    order = _order(
        request,
        {"centre": "centre_hz", "radio": "radio", "rate": "rate_hz", "width": "usable_hz"},
        "centre",
        "centre_hz,radio,rate_hz,usable_hz",
    )
    async with _open(request) as conn:
        values = await _params(request, conn)
        rows = await _rows(
            conn,
            f"""SELECT centre_hz,radio,rate_hz,usable_hz,report
            FROM viewer_derived.sweep_quiet WHERE sweep=%(id)s
            ORDER BY {order} LIMIT %(limit)s OFFSET %(offset)s""",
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
    """Planned and analysed visits per receiver and tuning, in plan order by default."""
    order = _order(
        request,
        {
            "position": "position",
            "centre": "centre_hz",
            "radio": "radio",
            "stage": "stage",
            "start": "start_t",
            "seconds": "seconds",
            "lost": "lost",
            "done": "done",
        },
        "position",
        "position",
    )
    async with _open(request) as conn:
        values = await _params(request, conn)
        rows = await _rows(
            conn,
            f"""SELECT centre_hz,radio,stage,start_t,seconds,lost,planned,done
            FROM viewer_derived.sweep_plan WHERE sweep=%(id)s ORDER BY {order}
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


def _outcome_filters(request: Request) -> tuple[str | None, str | None]:
    state, fault = (request.query_params.get(key) for key in ("state", "fault"))
    if (state is not None and state not in _STATES) or (fault is not None and fault not in _FAULTS):
        raise Problem("bad_filter", "Choose a detector state or fault class from the list.")
    return state, fault


_MATCH_OUTCOME = """(%(state)s::text IS NULL OR state=%(state)s OR
    (%(state)s='found' AND state='ran' AND count>0))
    AND (%(fault)s::text IS NULL OR fault=%(fault)s)"""


async def outcome_summary(request: Request) -> JSONResponse:
    """Count detector outcomes across every saved slice in one snapshot."""
    state, fault = _outcome_filters(request)
    key = request.path_params["snapshot"]
    values = {**_paging(request), "id": key, "state": state, "fault": fault}
    async with _open(request) as conn:
        await _radios(conn, key)
        total = await _rows(
            conn,
            "SELECT count(*) AS total FROM viewer_derived.sweep_plan WHERE sweep=%(id)s",
            values,
        )
        rows = await _rows(
            conn,
            f"""SELECT detector,stage,count(*) AS recorded,count(*) FILTER (WHERE state='ran') AS ran,
                count(*) FILTER (WHERE state='ran' AND count>0) AS found,
                count(*) FILTER (WHERE state='failed') AS failed,
                count(*) FILTER (WHERE state='disabled') AS disabled,
                count(*) FILTER (WHERE state='not examined') AS not_examined,
                sum(count) AS total_count,
                coalesce(array_agg(DISTINCT fault ORDER BY fault) FILTER (WHERE fault IS NOT NULL),
                    ARRAY[]::text[]) AS faults
            FROM viewer_derived.sweep_outcome WHERE sweep=%(id)s GROUP BY detector,stage
            HAVING bool_or({_MATCH_OUTCOME}) ORDER BY detector,stage LIMIT %(limit)s OFFSET %(offset)s""",
            values,
        )
    return _page("detectors", rows, values, total=total[0]["total"])


async def outcome_slices(request: Request) -> JSONResponse:
    """Page across slices affected by a detector and optional state and fault filters."""
    state, fault = _outcome_filters(request)
    detector = request.query_params.get("detector", "")
    if not detector or len(detector) > 100:
        raise Problem("bad_filter", "Choose a detector from the list.")
    key = request.path_params["snapshot"]
    values = {**_paging(request), "id": key, "detector": detector, "state": state, "fault": fault}
    async with _open(request) as conn:
        await _radios(conn, key)
        rows = await _rows(
            conn,
            f"""SELECT position,p.centre_hz,p.radio,p.start_t,o.state,o.count,o.fault
            FROM viewer_derived.sweep_outcome o JOIN viewer_derived.sweep_plan p USING(sweep,position)
            WHERE sweep=%(id)s AND detector=%(detector)s AND {_MATCH_OUTCOME}
            ORDER BY position LIMIT %(limit)s OFFSET %(offset)s""",
            values,
        )
    return _page("slices", rows, values)


async def compare(request: Request) -> JSONResponse:
    """First receiver minus second in dB across comparable bins of each tuning."""
    order = _order(
        request,
        {"centre": "centre_hz", "bins": "bins", "difference": "difference_db"},
        "centre",
        "centre_hz",
    )
    async with _open(request) as conn:
        values = await _params(request, conn)
        rows = await _rows(
            conn,
            f"""SELECT centre_hz,bins,
            CASE WHEN a=%(a)s THEN difference_db ELSE -difference_db END AS difference_db
            FROM viewer_derived.sweep_pair WHERE sweep=%(id)s AND
            ((a=%(a)s AND b=%(b)s) OR (a=%(b)s AND b=%(a)s))
            ORDER BY {order} LIMIT %(limit)s OFFSET %(offset)s""",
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
    Route("/sweep/snapshots", snapshots),
    Route("/sweep/{snapshot:uuid}/diff", snapshot_diff),
    Route("/sweep/{snapshot:uuid}/signals", signals),
    Route("/sweep/{snapshot:uuid}/signals/{key:uuid}", history),
    Route("/sweep/{snapshot:uuid}/quiet", quiet),
    Route("/sweep/{snapshot:uuid}/signals/{key:uuid}/observations", observations),
    Route("/sweep/{snapshot:uuid}/plan", plan),
    Route("/sweep/{snapshot:uuid}/outcomes", outcomes),
    Route("/sweep/{snapshot:uuid}/outcomes/summary", outcome_summary),
    Route("/sweep/{snapshot:uuid}/outcomes/slices", outcome_slices),
    Route("/sweep/{snapshot:uuid}/compare", compare),
    Route("/sweep/{snapshot:uuid}/growth", growth),
]
