"""Review unknown signals without scanning the archive on a page request."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer import ids, refresh, unknown
from airsweeper.viewer.api.changes import body, tables
from airsweeper.viewer.edits import bulk
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.paging import stamp

_PAGE = 50
_ORDER = " ORDER BY t DESC,key DESC,recording DESC"
_SIGNALS = "viewer_derived.unknown_signal"

_FAINT = """SELECT r.uid recording,b.uid::text key,b.t,NULL family,
    CASE WHEN b.freq_hz>0 THEN b.freq_hz END freq_hz,
    CASE WHEN b.bandwidth_hz>0 AND b.bandwidth_hz<'Infinity' THEN b.bandwidth_hz END bandwidth_hz,
    CASE WHEN b.seconds>0 AND b.seconds<'Infinity' THEN b.seconds END seconds,
    CASE WHEN abs(b.snr_db)<'Infinity' THEN b.snr_db END snr_db,
    CASE WHEN lower(trim(m.name)) NOT IN ('','unknown') THEN trim(m.name) END modulation,
    NULL symbol_rate,NULL repeat_seconds,
    CASE WHEN b.deviation_hz>0 AND b.deviation_hz<'Infinity' THEN b.deviation_hz END deviation_hz
FROM radio.burst b JOIN radio.recording r ON r.id=b.recording_id
LEFT JOIN radio.modulation m ON m.id=b.modulation_id WHERE NOT b.empty"""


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


async def _faint(conn: AsyncConnection, args: dict) -> list[dict]:
    if not await refresh.existing(conn, "radio.burst"):
        return []
    sql = _FAINT
    if "key" in args:
        if len(args["key"]) == 64:
            raise Problem("bad_cursor", "Start the list again.")
        # Seek on the index pair, keeping ties for the recording to settle.
        sql += """ AND (b.t,b.uid)<=(%(t)s,%(key)s::uuid)
            AND (b.t,b.uid,r.uid)<(%(t)s,%(key)s::uuid,%(rec)s)"""
    return await _read(
        conn, sql + f" ORDER BY b.t DESC,b.uid DESC,r.uid DESC LIMIT {_PAGE + 1}", args
    )


async def _names(conn: AsyncConnection, groups: set[str]) -> dict:
    rows = await conn.execute(
        "SELECT subject,value FROM viewer.edit WHERE kind='group_name' AND subject=ANY(%s)",
        (list(groups),),
    )
    return {subject: value async for subject, value in rows}


async def index(request: Request) -> JSONResponse:
    """Newest first, in bounded slices, even for a rare filter. Follow after until null.

    group opens every member with the newest as reference. moves shows the last replacement
    per recording. faint returns only non-empty energy bursts, without item keys or families.
    """
    params = request.query_params
    mode = params.get("view", "clear")
    group = unknown.group(params["group"]) if "group" in params else None
    if mode not in ("clear", "faint", "moves") or (mode == "faint" and group):
        raise Problem("bad_view", "Choose clear signals, faint energy or membership changes.")
    args: dict[str, Any] = {"group": group}
    where = _cursor(params.get("after", ""), args, moves=mode == "moves")
    order = _ORDER + (",joined DESC" if mode == "moves" else "")
    test = unknown.matches(params)
    reference = None
    async with tables(request.app.state.db.read()) as conn:
        if mode == "moves":
            source = "viewer_derived.unknown_move"
            if group:
                where += " AND family=%(group)s"
        elif group:
            source = f"({unknown.MEMBERS}) members"
            refs = await _read(conn, f"SELECT * FROM {source}{_ORDER} LIMIT 1", args)
            if refs:
                reference = refs[0]
        else:
            source = _SIGNALS
            where += " AND family IS NOT NULL"
        sql = f"SELECT * FROM {source} WHERE {where}{order} LIMIT {_PAGE + 1}"
        if mode == "clear" and not group:
            sql = f"SELECT u.*,coalesce({unknown.CHOICE},family) AS chosen FROM ({sql}) u{_ORDER}"
        rows = await _faint(conn, args) if mode == "faint" else await _read(conn, sql, args)
        items = []
        for row in rows[:_PAGE]:
            item = _place(row)
            if row["family"]:
                item["group"] = group or str(row.get("chosen", row["family"]))
            if mode == "moves":
                item["joined"] = row["joined"]
            elif test(row):
                item.update(unknown.measurements(row, reference))
            else:
                continue
            items.append(item)
        names = await _names(
            conn, {i["group"] for i in items if "group" in i} | ({group} if group else set())
        )
        state = await refresh.status(conn, "" if mode == "faint" else unknown.STEP)
    after = None
    if len(rows) > _PAGE:
        last = rows[_PAGE - 1]
        after = "|".join((stamp(last["t"]), last["key"], last["recording"].hex))
        if mode == "moves":
            after += "|1" if last["joined"] else "|0"
    return JSONResponse(
        state
        | {
            "items": items,
            "names": names,
            "after": after,
            "through": stamp(rows[:_PAGE][-1]["t"]) if rows else None,
            "reference": _place(reference) | unknown.measurements(reference, None)
            if reference
            else None,
            "writable": bool(request.app.state.settings.edit_dsn),
        }
    )


async def preview(request: Request) -> JSONResponse:
    """Freeze a whole family minus omissions for a tag or merge, or the omissions for a split."""
    asked = await body(request)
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
                conn, f"SELECT FROM ({unknown.MEMBERS}) m LIMIT 1", {"group": target}
            ):
                raise Problem("bad_group", "Choose a different group with members.")
        keys = [key for key, _ in places]
        recordings = [rec for _, rec in places]
        args = {"group": source, "keys": keys, "recordings": recordings, "split": action == "split"}
        selected, total = await bulk.freeze(
            conn,
            f"""e.kind='signal' AND e.protocol_id=(SELECT id FROM radio.protocol WHERE name='unknown')
            AND EXISTS(
            SELECT FROM ({unknown.MEMBERS}) m
            WHERE e.uid=left(m.key,32)::uuid AND e.event_key=m.key AND r.uid=m.recording
            AND %(split)s=EXISTS(SELECT FROM unnest(%(keys)s::text[],%(recordings)s::uuid[]) w(key,recording)
                WHERE w.key=m.key AND w.recording=m.recording))""",
            args,
        )
        if not total or (action == "split" and total != len(places)):
            raise Problem("empty_group", "Check the current members and choose again.", 409)
    return JSONResponse({"selection": str(selected), "items": total, "target": target})


routes = [Route("/unknown", index), Route("/unknown/preview", preview, methods=["POST"])]
