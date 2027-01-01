"""Review unknown signals without scanning the archive on a page request."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer import ids, refresh, unknown, waveform_cache, waveforms
from airsweeper.viewer.api.changes import body, tables
from airsweeper.viewer.api.survey_groups import survey_groups
from airsweeper.viewer.edits import bulk
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.names import title
from airsweeper.viewer.paging import stamp

_PAGE = 50
_LOOK = 1000  # how many rows a page may pass over as likely noise
_ORDER = " ORDER BY t DESC,key DESC,recording DESC"
_SIGNALS = "viewer_derived.unknown_signal"

# As in Follows, check the whole set including equal-sized swaps. Include the
# ordering time so saved page boundaries are safe to reuse after a reload.
_MEMBERSHIP = """SELECT concat(count(*),':',bit_xor(hashtextextended(
    key||recording::text||t::text,0))) FROM ({}) members"""

_FAINT = """SELECT b.uid,b.recording_id,b.freq_hz channel,b.bandwidth_hz width,b.level_db,r.start,
    r.uid recording,b.uid::text key,b.t,NULL family,
    CASE WHEN b.freq_hz>0 THEN b.freq_hz END freq_hz,
    CASE WHEN b.bandwidth_hz>0 AND b.bandwidth_hz<'Infinity' THEN b.bandwidth_hz END bandwidth_hz,
    CASE WHEN b.seconds>0 AND b.seconds<'Infinity' THEN b.seconds END seconds,
    CASE WHEN abs(b.snr_db)<'Infinity' THEN b.snr_db END snr_db,
    CASE WHEN lower(trim(m.name)) NOT IN ('','unknown') THEN trim(m.name) END modulation,
    NULL::real symbol_rate,NULL::real repeat_seconds,
    CASE WHEN b.deviation_hz>0 AND b.deviation_hz<'Infinity' THEN b.deviation_hz END deviation_hz,
    CASE WHEN b.occupied_hz>0 AND b.occupied_hz<'Infinity' THEN b.occupied_hz END occupied_hz,
    CASE WHEN b.line_hz>0 AND b.line_hz<'Infinity' THEN b.line_hz END line_hz,
    CASE WHEN b.levels>0 THEN b.levels END levels,
    b.detail->'periodicity' periodicity,b.detail->'fragment' fragment
FROM radio.burst b JOIN radio.recording r ON r.id=b.recording_id
LEFT JOIN radio.modulation m ON m.id=b.modulation_id WHERE NOT b.empty"""

# Earlier harvests started a burst so low that noise crossed the line. They gave each burst the
# mean strength of its window, which a later one does not. That equality tells the rows apart
# without a list of decoder versions. The limits come from raw samples: at most 100 ms, a window
# under 4 dB, and a burst less than 1.5 dB above the mean of its window.
_NOISE = """SELECT f.*,CASE WHEN round(f.seconds*1000)<=100 AND f.snr_db<4
    AND abs(f.level_db)<'Infinity' THEN (
    SELECT min(f.level_db-10*log(w.noise)-w.mean) FROM radio.channel_level c
    CROSS JOIN LATERAL unnest(c.first_s,c.last_s,c.noise,c.mean) w(first,last,noise,mean)
    WHERE c.recording_id=f.recording_id AND c.freq_hz=f.channel AND c.width_hz::real=f.width
    AND w.noise>0 AND abs(w.mean-f.snr_db)<0.001
    AND date_part('epoch',f.t-f.start) BETWEEN w.first-0.01 AND w.last+0.01) END above_window_db
FROM ({}) f ORDER BY f.t DESC,f.uid DESC,f.recording DESC"""
_NOISE_DB = 1.5
_PERIODS = ("transition_hz", "power_hz", "interval_ms")
# Match the measured values the response can actually show, not merely an object key.
_PERIODIC = " OR ".join(
    f"(jsonb_typeof(periodicity->'{name}')='number' AND periodicity->'{name}'>'0'::jsonb"
    f" AND periodicity->'{name}'<='1e308'::jsonb)"
    for name in _PERIODS
)


def _faint_filters(params: Mapping[str, str], args: dict) -> str:
    clauses = []
    if levels := params.get("levels"):
        args["levels"], args["levels_max"] = unknown.bounds(levels)
        clauses.append(" AND levels BETWEEN %(levels)s AND %(levels_max)s")
    if periodicity := params.get("has_periodicity"):
        if periodicity not in ("1", "0"):
            raise Problem("bad_periodicity", "Choose with or without measured periodicity.")
        clauses.append(f" AND ({_PERIODIC}) IS {'TRUE' if periodicity == '1' else 'NOT TRUE'}")
    return "".join(clauses)


def _faint_detail(row: dict) -> dict:
    # Loader facts may contain other content. Only show declared measurement fields.
    detail = {}
    if isinstance(periodicity := row["periodicity"], dict):
        measured = {
            name: value
            for name in _PERIODS
            if type(value := periodicity.get(name)) in (int, float) and 0 < value <= 1e308
        }
        if measured:
            detail["periodicity"] = measured
    if isinstance(fragment := row["fragment"], dict):
        measured = {
            name: value
            for name in ("symbols", "symbol_rate", "offset_hz", "slot_type", "levels")
            if type(value := fragment.get(name)) in (int, float) and -1e308 <= value <= 1e308
        }
        if fragment.get("protocol") in ("dmr", "flex"):
            measured["protocol"] = fragment["protocol"]
        if fragment.get("certainty") == "likely":
            measured["certainty"] = "likely"
        if measured:
            detail["fragment"] = measured
    return detail


def _place(row: dict) -> dict:
    return {
        "recording": row["recording"].hex,
        "t": stamp(row["t"]),
        **({"key": row["key"]} if len(row["key"]) == 64 else {"uid": UUID(row["key"]).hex}),
    }


def _cursor(after: str, args: dict, *, moves: bool) -> str:
    if not after:
        return "true"
    try:
        t, key, rec, *tail = after.split("|")
        if moves:
            if tail not in (["1"], ["0"]):
                raise ValueError
            args["joined"] = tail == ["1"]
        elif tail:
            raise ValueError
        when = datetime.fromisoformat(t)
        if not when.tzinfo:
            raise ValueError
        args.update(t=when, key=ids.item(key) if len(key) == 64 else str(UUID(key)), rec=UUID(rec))
    except ValueError as exc:
        raise Problem("bad_cursor", "Start the list again.") from exc
    if moves:
        return "(t,key,recording,joined)<(%(t)s,%(key)s,%(rec)s,%(joined)s)"
    return "(t,key,recording)<(%(t)s,%(key)s,%(rec)s)"


async def _read(conn: AsyncConnection, sql: str, args: dict) -> list[dict[str, Any]]:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(sql.encode(), args)
        return await cur.fetchall()


async def _faint(conn: AsyncConnection, args: dict, filters: str, limit: int) -> list[dict]:
    if not await refresh.existing(conn, "radio.burst"):
        return []
    sql = _FAINT
    if "key" in args:
        if len(args["key"]) == 64:
            raise Problem("bad_cursor", "Start the list again.")
        # Seek on the index pair, keeping ties for the recording to settle.
        sql += """ AND (b.t,b.uid)<=(%(t)s,%(key)s::uuid)
            AND (b.t,b.uid,r.uid)<(%(t)s,%(key)s::uuid,%(rec)s)"""
    sql = f"""SELECT * FROM ({sql}) bursts WHERE {filters}
        ORDER BY t DESC,uid DESC,recording DESC LIMIT {limit + 1}"""
    return await _read(conn, _NOISE.format(sql), args)


def _likely_noise(row: dict) -> bool:
    above = row.get("above_window_db")
    return above is not None and above < _NOISE_DB


async def _groups(
    conn: AsyncConnection, params: Mapping[str, str], args: dict, filters: str
) -> list[dict]:
    """Rank matching members after hand moves. Fetch the latest example for each card."""
    tests = ["u.family IS NOT NULL", filters]
    if params.get("explained") != "1":
        tests.append("u.checked_reason IS NULL")
    where = ""
    if after := params.get("after"):
        args["after"] = unknown.group(after)
        rank = "repeating,structured,coalesce(best_snr_db,'-Infinity'),members,chosen"
        where = f"WHERE ({rank})<(SELECT {rank} FROM ranked WHERE chosen=%(after)s)"
    order = "ORDER BY repeating DESC,structured DESC,best_snr_db DESC NULLS LAST,members DESC,chosen DESC"
    return await _read(
        conn,
        f"""WITH matched AS NOT MATERIALIZED (
        SELECT u.*,coalesce(m.target,u.family) chosen FROM {_SIGNALS} u LEFT JOIN (
            SELECT i.key,i.recording,(d.value#>>'{{}}')::uuid target
            FROM viewer.edit d JOIN viewer.item i ON i.id=d.item WHERE d.kind='signal_group'
        ) m USING(key,recording) WHERE {" AND ".join(tests)}
    ), ranked AS (
        SELECT chosen,count(*) members,max(t) latest,max(snr_db) best_snr_db,
            percentile_cont(ARRAY[0.25,0.75]) WITHIN GROUP (ORDER BY snr_db) snr_quartiles,
            ARRAY[count(*) FILTER (WHERE repeat_seconds<1),
                  count(*) FILTER (WHERE repeat_seconds>=1 AND repeat_seconds<10),
                  count(*) FILTER (WHERE repeat_seconds>=10 AND repeat_seconds<60),
                  count(*) FILTER (WHERE repeat_seconds>=60)] repeat_counts,
            bool_or(pattern) structured,
            bool_or(repeat_seconds IS NOT NULL) OR coalesce(min(date_part('epoch',t)+seconds)
                <=max(date_part('epoch',t)),false) repeating
        FROM matched GROUP BY chosen
    )
    SELECT example.*,p.members,p.best_snr_db,p.structured,p.repeating,p.snr_quartiles,p.repeat_counts
    FROM (SELECT * FROM ranked {where} {order} LIMIT {_PAGE + 1}) p
    CROSS JOIN LATERAL (SELECT m.* FROM matched m WHERE m.t=p.latest AND m.chosen=p.chosen
        ORDER BY key DESC,recording DESC LIMIT 1) example {order}""",
        args,
    )


async def _names(conn: AsyncConnection, groups: set[str]) -> dict:
    rows = await conn.execute(
        "SELECT subject,value FROM viewer.edit WHERE kind='group_name' AND subject=ANY(%s)",
        (list(groups),),
    )
    return {subject: value async for subject, value in rows}


async def index(request: Request) -> JSONResponse:
    """Rank whole groups or list readings newest first. Follow after until null.

    group opens every member with the newest as reference. moves shows the last replacement
    per recording. faint returns only non-empty energy bursts, without item keys or families.
    It leaves out likely noise and counts what this page passed over. noise=1 includes it, marked.
    occupied_hz and line_hz accept exact values or inclusive ranges. Faint also accepts levels
    and has_periodicity (1 for measured periodicity, 0 for no measurement).
    explained=1 includes clear readings that a known signal, a clock or other lines explain. Its overlap field
    gives the reason and names the signal, if there is one. Counts cover all clear readings.
    """
    params = request.query_params
    mode = params.get("view", "clear")
    group = unknown.group(params["group"]) if "group" in params else None
    if mode not in ("clear", "faint", "moves", "groups") or (mode in ("faint", "groups") and group):
        raise Problem(
            "bad_view", "Choose groups, clear signals, faint energy or membership changes."
        )
    args: dict[str, Any] = {"group": group}
    where = _cursor(
        params.get("after", "") if mode != "groups" else "", args, moves=mode == "moves"
    )
    order = _ORDER + (",joined DESC" if mode == "moves" else "")
    filters = unknown.filters(params, args)
    if mode == "faint":
        filters += _faint_filters(params, args)
    reference = None
    hidden = None
    include = params.get("explained") == "1"
    noise = params.get("noise") == "1"
    explained = []
    async with tables(request.app.state.db.read()) as conn:
        if mode in ("clear", "groups"):
            counts = await conn.execute("""SELECT checked_protocol,
                    CASE WHEN checked_protocol IS NULL THEN checked_reason END line,count(*)
                FROM viewer_derived.unknown_signal WHERE checked_reason IS NOT NULL
                GROUP BY checked_protocol,line ORDER BY count(*) DESC,checked_protocol,line""")
            explained = [
                {"protocol": p, "title": unknown.LINES.get(line) or title(p), "count": n}
                async for p, line, n in counts
            ]
        if mode == "faint":
            rows = await _faint(conn, args, filters, _PAGE if noise else _LOOK)
        elif mode == "groups":
            rows = await _groups(conn, params, args, filters)
        else:
            source = _SIGNALS
            if mode == "moves":
                source = "viewer_derived.unknown_move"
                if group:
                    where += " AND family=%(group)s"
            elif group:
                source = f"({unknown.members(include)}) members"
                refs = await _read(conn, f"SELECT * FROM {source}{_ORDER} LIMIT 1", args)
                if refs:
                    reference = refs[0]
            elif not include:
                where += " AND checked_reason IS NULL"
            if mode == "clear":
                where += f" AND {filters}"
            sql = f"SELECT * FROM {source} WHERE {where}{order} LIMIT {_PAGE + 1}"
            if mode == "clear" and not group:
                sql = (
                    f"SELECT u.*,coalesce({unknown.CHOICE},family) AS chosen FROM ({sql}) u{_ORDER}"
                )
            rows = await _read(conn, sql, args)
        page = rows[:_PAGE]
        end = len(page)
        if mode == "faint" and not noise:
            page, hidden, end = [], 0, 0
            for row in rows[:_LOOK]:
                end += 1
                if _likely_noise(row):
                    hidden += 1
                else:
                    page.append(row)
                if len(page) == _PAGE:
                    break
        items = []
        for row in page:
            item = _place(row)
            if row["family"]:
                item["group"] = group or str(row.get("chosen", row["family"]))
            if mode == "moves":
                item["joined"] = row["joined"]
            elif mode == "groups":
                item.update(unknown.measurements(row, None))
                item.update(
                    {key: row[key] for key in ("members", "best_snr_db", "structured", "repeating")}
                )
                item.update(snr_quartiles=row["snr_quartiles"], repeat_counts=row["repeat_counts"])
            else:
                item.update(unknown.measurements(row, reference))
                if mode == "faint":
                    item.update(levels=row["levels"], detail=_faint_detail(row))
                if _likely_noise(row):
                    item["noise"] = {"above_window_db": row["above_window_db"]}
            items.append(item)
        names = await _names(
            conn, {i["group"] for i in items if "group" in i} | ({group} if group else set())
        )
        state = await refresh.status(conn, "" if mode == "faint" else unknown.STEP)
        if mode != "moves" and page and request.app.state.settings.roots.get("clips"):
            spectra = await conn.execute(
                """SELECT DISTINCT s.recording FROM viewer_derived.clip_set s
                JOIN viewer_derived.spectrum p ON p.set_id=s.id
                WHERE s.recording=ANY(%s) AND s.state='available' AND p.state='available'""",
                (list({row["recording"] for row in page}),),
            )
            state["spectra"] = [uid.hex async for (uid,) in spectra]
        settings = request.app.state.settings
        if settings.waveform_error:
            state["waveform_error"] = settings.waveform_error
        elif mode in ("clear", "groups") and settings.waveform:
            state["waveforms"] = await waveform_cache.indexed(
                conn, [(row["recording"], row["key"]) for row in page], settings.waveform.space
            )
        if mode == "clear" and group:
            membership = await (
                await conn.execute(_MEMBERSHIP.format(unknown.members(include)), args)
            ).fetchone()
            assert membership
            state.update(membership=membership[0], members=int(membership[0].split(":")[0]))
    after = None
    if len(rows) > end:
        last = rows[end - 1]
        after = "|".join((stamp(last["t"]), last["key"], last["recording"].hex))
        if mode == "groups":
            after = str(last["chosen"])
        elif mode == "moves":
            after += "|1" if last["joined"] else "|0"
    return JSONResponse(
        state
        | {
            "items": items,
            "explained": explained,
            "names": names,
            "after": after,
            "through": stamp(rows[end - 1]["t"]) if rows else None,
            "hidden": hidden,
            "reference": _place(reference) | unknown.measurements(reference, None)
            if reference
            else None,
            "writable": bool(request.app.state.settings.edit_dsn),
        }
    )


async def preview(request: Request) -> JSONResponse:
    """Freeze a whole family minus omissions for a tag or merge, or the omissions for a split."""
    asked = await body(request)
    members = unknown.members(asked.get("explained") is True)
    source = unknown.group(asked.get("group"))
    action = asked.get("action")
    if action not in ("split", "merge", "tag"):
        raise Problem("bad_action", "Choose split, merge or tag.")
    omitted = asked.get("omit", [])
    if not isinstance(omitted, list) or len(omitted) > 10000:
        raise Problem("bad_items", "Leave out at most 10,000 members.")
    places = set()
    for item in omitted:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("key"), str)
            or len(item["key"]) != 64
            or not isinstance(item.get("recording"), str)
        ):
            raise Problem("bad_items", "Choose members of the group.")
        places.add((ids.item(item["key"]), ids.recording(item["recording"])))
    target = str(uuid4()) if action == "split" else None
    async with tables(request.app.state.db.edit(30)) as conn:
        if action == "merge":
            target = unknown.group(asked.get("target"))
            if target == source or not await _read(
                conn, f"SELECT FROM ({members}) m LIMIT 1", {"group": target}
            ):
                raise Problem("bad_group", "Choose a different group with members.")
        keys = [key for key, _ in places]
        recordings = [rec for _, rec in places]
        args: dict[str, Any] = {
            "group": source,
            "keys": keys,
            "recordings": recordings,
            "split": action == "split",
        }
        # Older callers have no saved review. For a reviewed group the check and
        # freeze must share a snapshot even if a refresh commits during preview.
        checked = "membership" in asked
        if checked:
            args["membership"] = str(asked["membership"])
        check = f"AND ({_MEMBERSHIP.format(members)})=%(membership)s" if checked else ""
        selected, total = await bulk.freeze(
            conn,
            f"""e.kind='signal' AND e.protocol_id=(SELECT id FROM radio.protocol WHERE name='unknown')
            {check}
            AND EXISTS(
            SELECT FROM ({members}) m
            WHERE e.uid=left(m.key,32)::uuid AND e.event_key=m.key AND r.uid=m.recording
            AND %(split)s=EXISTS(SELECT FROM unnest(%(keys)s::text[],%(recordings)s::uuid[]) w(key,recording)
                WHERE w.key=m.key AND w.recording=m.recording))""",
            args,
        )
        expected = total + len(places)
        if checked and (
            not total or (action != "split" and not args["membership"].startswith(f"{expected}:"))
        ):
            raise Problem(
                "members_changed", "The group has changed. Review its members again.", 409
            )
        if not total or (action == "split" and total != len(places)):
            raise Problem("empty_group", "Check the current members and choose again.", 409)
    return JSONResponse({"selection": str(selected), "items": total, "target": target})


async def similar(request: Request) -> JSONResponse:
    """Look up similar shapes without serving samples or model vectors."""
    model = request.app.state.settings.waveform
    if not model:
        raise Problem("waveforms_off", "Local waveform indexing is off.", 404)
    params = request.query_params
    rec = ids.recording(params.get("recording", ""))
    key = ids.item(params.get("key", ""))
    async with tables(request.app.state.db.read()) as conn:
        items = await waveforms.similar(conn, rec, key, model.space)
    return JSONResponse({"items": items})


routes = [
    Route("/unknown", index),
    Route("/unknown/similar", similar),
    Route("/unknown/survey", survey_groups),
    Route("/unknown/preview", preview, methods=["POST"]),
]
