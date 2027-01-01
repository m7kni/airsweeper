"""What was recorded, what was read from it, and what is missing.

A recording can have several states. A time without a recording has one of its own, which depends
on what is known about the schedule. No reply holds a stored path or the name of a file.
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import stat
from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from pathlib import Path
from typing import Any, LiteralString
from urllib.parse import urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.harvest.evidence import LOADER
from airsweeper.harvest.move_schema import ACCEPTED_ROOTS
from airsweeper.harvest.replica import SOURCE
from airsweeper.viewer import content, files, ids, refresh
from airsweeper.viewer.api.summary import _open
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.media import catalogue
from airsweeper.viewer.names import title
from airsweeper.viewer.paging import stamp

STATES = ("heard", "silent", "unknown", "failed", "import_failed", "waiting", "media_missing")
JOBS = ("failed", "import_failed", "stalled", "running", "waiting", "queued", "done")
_MOST = 200
_LONGEST = timedelta(days=8)  # of one timeline
_SPANS = 2000  # recordings on one timeline
_RECENT = timedelta(days=7)  # a receiver that recorded this lately belongs on a timeline
_BREAK = timedelta(seconds=1)  # a shorter pause between two recordings is not a gap
_FILTERS = frozenset(
    (
        *("from", "to", "min_seconds", "max_seconds", "low", "high", "rate", "receiver"),
        *("stage", "state", "after", "limit"),
    )
)
Row = dict[str, Any]


def _only(request: Request, *known: str) -> None:
    """Refuse an unknown filter. Leaving it out in silence would show the wrong recordings."""
    given = [name for name, _ in request.query_params.multi_items()]
    if set(given) - set(known):
        raise Problem("bad_filter", "There is no such filter for recordings.")
    if len(given) > len(set(given)) and known != ("recording",):
        raise Problem("bad_filter", "Give each filter for recordings only once.")


# One that ended just as the time begins is not in it.
_FROM = "(start>=%(from)s OR start+coalesce(seconds,0)*interval '1 second'>%(from)s)"


def _moment(request: Request, name: str) -> datetime | None:
    text = request.query_params.get(name)
    if text is None:
        return None
    try:
        # A plus sign in an address means a space.
        value = datetime.fromisoformat(text.replace(" ", "+"))
        if value.tzinfo:
            return value.astimezone(UTC)
    except ValueError, OverflowError:
        pass
    raise Problem("bad_time", f"{name} must be a time with its zone, such as 2025-01-01T20:00Z.")


def _span(request: Request) -> tuple[datetime, datetime]:
    start, end = _moment(request, "from"), _moment(request, "to")
    if not start or not end or start >= end:
        raise Problem("bad_time", "Give from and to, with from before to.")
    return start, end


def _number(request: Request, name: str) -> int | None:
    text = request.query_params.get(name)
    if text is None:
        return None
    if not (text.isascii() and text.isdigit() and len(text) < 16):
        raise Problem("bad_number", f"{name} must be a whole number.")
    return int(text)


def _limit(request: Request) -> int:
    limit = _number(request, "limit")
    return 100 if limit is None else max(1, min(limit, _MOST))


def _choice(request: Request, known: Iterable[str]) -> str | None:
    state = request.query_params.get("state")
    if state is not None and state not in known:
        raise Problem("bad_state", "There is no such state.")
    return state


async def _rows(conn: AsyncConnection, query: str, values: Row | None = None) -> list[Row]:
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(query.encode(), values or {})
        return await cursor.fetchall()


async def _may_read(conn: AsyncConnection, table: str) -> bool:
    [row] = await _rows(
        conn, "SELECT has_table_privilege(%(table)s,'SELECT') AS may", {"table": table}
    )
    return row["may"]


async def _jobs(conn: AsyncConnection, *, latest_load: bool = False) -> str | None:
    """SQL for the jobs of a shared harvest with the state that a reader needs, if it has a queue."""
    there = await refresh.existing(conn, "radio.harvest_job", "radio.harvest_move")
    if "radio.harvest_job" not in there:
        return None
    lost, source = "", SOURCE
    if "radio.harvest_move" in there and await _may_read(conn, "radio.harvest_move"):
        # After a release move, nobody will run or load the jobs of the queue that lost. The first
        # move makes this table, so the right to read it can be missing. Those jobs then still show.
        lost = f"""LEFT JOIN ({ACCEPTED_ROOTS}) a USING(plan)
            WHERE NOT EXISTS(SELECT FROM radio.harvest_move m
            WHERE m.phase='accepted' AND m.previous=j.plan OR m.phase='reverted' AND m.plan=j.plan)"""
        source = SOURCE.replace("j.plan", "coalesce(a.original,j.plan)")
    last = ""
    if latest_load:
        [column] = await _rows(
            conn,
            """SELECT EXISTS(SELECT FROM pg_attribute WHERE attrelid=to_regclass('radio.harvest_job')
            AND attname='last_loaded' AND NOT attisdropped) AS present""",
        )
        # Release moves still write loaded. Queues from an older seed have only loaded.
        mark = "greatest(j.loaded,j.last_loaded)" if column["present"] else "j.loaded"
        last = f"{mark} AS last_loaded,"
    return f"""(SELECT {source} AS source,j.plan,j.seconds,j.node,j.attempt,j.crashes,j.heartbeat,
        j.loaded,{last}j.error,j.load_error,CASE
            WHEN j.state='error' THEN 'failed'
            WHEN j.state='running' AND j.expires<=now() THEN 'stalled'
            WHEN j.state='running' THEN 'running'
            WHEN j.state IN ('ready','kept') THEN 'queued'
            WHEN j.load_error IS NOT NULL THEN 'import_failed'
            WHEN j.loaded IS NULL THEN 'waiting' ELSE 'done' END AS state
        FROM radio.harvest_job j {lost})"""


async def _described(conn: AsyncConnection, source: str = "radio.recording") -> str:
    """SQL for every recording with its states.

    "rows" is the loader's own total for each decoder, so items are not counted here.
    """
    there = await refresh.existing(conn, "radio.harvest_source", "radio.reading_minute")
    failed = "false"
    state, loader, joins = "NULL::text", "false", ""
    if "radio.harvest_source" in there:
        joins = "LEFT JOIN radio.harvest_source h ON h.recording_id=r.id"
        # As JSON, because an older copy has no "loader" column.
        loader = f"coalesce(coalesce((to_jsonb(h)->>'loader')::int,1)<{LOADER} AND h.source IS NOT NULL,false)"
        failed = """coalesce((SELECT i.details->>'result'='failed' FROM radio.import_run i
            WHERE i.source=h.source ORDER BY i.run_id DESC LIMIT 1),false)"""
        if jobs := await _jobs(conn):
            joins += f" LEFT JOIN {jobs} j ON j.source=h.source"
            state = "j.state"
    searched = "false"  # looked up last, and only for a recording without items
    if "radio.reading_minute" in there:
        searched = """EXISTS(SELECT FROM radio.reading_minute m
            WHERE m.recording_id=d.id AND m.state IN ('empty','found'))"""
    return f"""(SELECT d.*,array_remove(ARRAY[
            CASE WHEN failed THEN 'failed' END,
            CASE WHEN job='import_failed' THEN 'import_failed' END,
            CASE WHEN waiting THEN 'waiting' END,
            CASE WHEN rows>0 THEN 'heard'
                WHEN failed OR waiting OR job='import_failed' THEN NULL
                WHEN {searched} THEN 'silent' ELSE 'unknown' END],NULL) AS states
        FROM (SELECT f.*,failed_run OR coalesce(job='failed',false) AS failed,
                coalesce(job='waiting',false) OR older AND job IS DISTINCT FROM 'import_failed' AS waiting
            FROM (SELECT r.id,r.uid,r.radio AS receiver,r.stage,r.start,r.seconds,r.centre_hz,r.rate,
                r.setup->'capture' AS capture,{state} AS job,{loader} AS older,{failed} AS failed_run,
                coalesce((SELECT sum(b.rows) FROM radio.batch b
                    WHERE b.recording_id=r.id),0)::bigint AS rows
                FROM {source} r {joins}) f) d)"""


def _end(row: Row) -> datetime | None:
    return None if row["seconds"] is None else row["start"] + timedelta(seconds=row["seconds"])


def _whole(value: Any) -> int | None:
    return value if type(value) is int else None


def _band(row: Row) -> tuple[int | None, int | None]:
    """The part of the spectrum that can be used, or the whole width where that is not known."""
    capture = row["capture"] if isinstance(row["capture"], dict) else {}
    width = _whole(capture.get("usable_hz")) or 0
    if row["centre_hz"] is None or not row["rate"]:
        return None, None
    if not 0 < width <= row["rate"]:
        width = row["rate"]
    return row["centre_hz"] - width // 2, row["centre_hz"] + width // 2


async def _plans(conn: AsyncConnection, start: datetime, end: datetime) -> list[Row]:
    if not await refresh.existing(conn, "viewer_derived.plan"):
        return []
    return await _rows(
        conn,
        """SELECT receiver,start_t AS start,end_t AS end,low_hz,high_hz FROM viewer_derived.plan
        WHERE start_t<%(end)s AND end_t>%(start)s ORDER BY start_t,receiver""",
        {"start": start, "end": end},
    )


def _public_plan(plan: Row) -> Row:
    return {**plan, "start": stamp(plan["start"]), "end": stamp(plan["end"])}


def _planned(row: Row, plans: list[Row]) -> Row:
    """The plan that this recording belongs to. A recorder can start late or use another receiver."""
    start, end = row["start"], _end(row) or row["start"] + _BREAK
    low, high = _band(row)

    def shared(plan: Row) -> timedelta:
        return min(end, plan["end"]) - max(start, plan["start"])

    def near(plan: Row) -> tuple[bool, bool]:
        band = (
            low is not None and high is not None and plan["low_hz"] < high and low < plan["high_hz"]
        )
        return band, plan["receiver"] == row["receiver"]

    nearby = [plan for plan in plans if shared(plan) > timedelta()]
    planned = [plan for plan in nearby if plan["low_hz"] is not None and any(near(plan))]
    if planned:
        best = max(planned, key=lambda plan: (sum(near(plan)), shared(plan)))
        return {"state": "planned", **_public_plan(best)}
    idle = any(plan["receiver"] == row["receiver"] for plan in nearby)
    return {"state": "not_planned" if idle else "unknown"}


def _public(row: Row, plans: list[Row]) -> Row:
    end = _end(row)
    low, high = _band(row)
    names = ("receiver", "stage", "seconds", "centre_hz", "rate", "rows", "states")
    return {
        "recording": row["uid"].hex,
        **{name: row[name] for name in names},
        "start": stamp(row["start"]),
        "end": stamp(end) if end else None,
        "low_hz": low,
        "high_hz": high,
        "plan": _planned(row, plans),
    }


async def _plans_of(conn: AsyncConnection, rows: list[Row]) -> list[Row]:
    if not rows:
        return []
    return await _plans(
        conn,
        min(row["start"] for row in rows),
        max(_end(row) or row["start"] + _BREAK for row in rows),
    )


async def _media(request: Request, uids: list[UUID]) -> dict[str, Row]:
    """Whether the stored audio of each recording is still there. What it holds is checked on play."""
    async with _open(request) as conn:
        rows = await _rows(
            conn,
            f"""WITH wanted AS MATERIALIZED (SELECT id,uid,start,
                    start+coalesce(seconds,86400)*interval '1 second' AS stop
                FROM radio.recording WHERE uid=ANY(%(uids)s))
            SELECT w.uid,c.mp3 FROM radio.event e JOIN wanted w ON w.id=e.recording_id
            JOIN radio.call c ON c.event_id=e.id JOIN radio.protocol p ON p.id=e.protocol_id
            WHERE e.kind='call' AND e.t>=(SELECT min(start) FROM wanted)-interval '1 hour'
                AND e.t<=(SELECT max(stop) FROM wanted)+interval '1 hour'
                AND NOT {content.ENCRYPTED} AND c.mp3<>''
                AND p.name=ANY(%(audible)s)""",
            {"uids": uids, "audible": sorted(files.AUDIBLE)},
        )
    paths: dict[str, list[str]] = {uid.hex: [] for uid in uids}
    for row in rows:
        paths[row["uid"].hex].append(row["mp3"])
    store, away = request.app.state.files, {}
    turn = asyncio.Semaphore(4)  # the threads of a folder are also for whoever plays a call

    async def one(stored: list[str]) -> Row:
        async with turn:
            return await _there(store, stored, away)

    found = await asyncio.gather(*(one(stored) for stored in paths.values()))
    return dict(zip(paths, found, strict=True))


async def _there(store: files.Files, stored: list[str], away: dict[str, str]) -> Row:
    """Look for these files, one folder at a time. "away" remembers a storage that did not answer."""
    if not stored:
        return {"state": "none", "expected": 0, "missing": 0}
    folders: dict[tuple[str, Path, tuple[str, ...]], list[str]] = defaultdict(list)
    missing, trouble = 0, ""
    for path in stored:
        try:
            name, root, parts = store._place(path)
            folders[name, root.folder, parts[:-1]].append(parts[-1])
        except Problem as problem:
            trouble = files._code(problem)
    for (name, root, parts), names in folders.items():

        def count(step: files.Step, root=root, parts=parts, names=names) -> int:
            folder = files._open(root, parts, step) if parts else files._open_root(root)
            try:
                gone = 0
                for one in names:
                    step()
                    try:
                        info = os.stat(one, dir_fd=folder, follow_symlinks=False)
                        gone += not stat.S_ISREG(info.st_mode) or not info.st_size
                    except FileNotFoundError:
                        gone += 1
                return gone
            finally:
                os.close(folder)

        try:
            if name in away:
                trouble = away[name]
                continue
            missing += await store._lanes[name].run(count)
        except Problem as problem:
            code = files._code(problem)
            if code in ("folder_missing", "file_missing"):
                missing += len(names)
                continue
            trouble = code
            if code.startswith("storage_"):
                away[name] = code
    state = "media_missing" if missing else trouble or "available"
    return {"state": state, "expected": len(stored), "missing": missing}


def _place(text: str | None) -> Row:
    if text is None:
        return {}
    try:
        at, _, uid = text.partition("_")
        return {"after_t": datetime.fromisoformat(at), "after_uid": ids.recording(uid)}
    except ValueError, Problem:
        raise Problem("bad_place", "This place in the list cannot be read.") from None


def _filters(request: Request) -> Row:
    values: Row = {
        "from": _moment(request, "from"),
        "to": _moment(request, "to"),
        **{n: _number(request, n) for n in ("min_seconds", "max_seconds", "low", "high", "rate")},
        "receiver": request.query_params.get("receiver"),
        "stage": request.query_params.get("stage"),
        "state": _choice(request, STATES),
    }
    if values["from"] and values["to"] and values["from"] >= values["to"]:
        raise Problem("bad_time", "The start must be before the end.")
    for low, high, what in (("min_seconds", "max_seconds", "length"), ("low", "high", "centre")):
        if values[low] is not None and values[high] is not None and values[low] > values[high]:
            raise Problem("bad_number", f"The minimum {what} cannot exceed the maximum.")
    return values


def _where(values: Row, receiver: str = "receiver") -> str:
    where = {
        "from": _FROM,
        "to": "start<%(to)s",
        "min_seconds": "seconds>=%(min_seconds)s",
        "max_seconds": "seconds<=%(max_seconds)s",
        "low": "centre_hz>=%(low)s",
        "high": "centre_hz<=%(high)s",
        "rate": "rate=%(rate)s",
        "receiver": f"{receiver}=%(receiver)s",
        "stage": "stage=%(stage)s",
        "state": "%(state)s=ANY(states)",
    }
    return (
        " AND ".join(text for name, text in where.items() if values.get(name) is not None) or "true"
    )


_SORTS = ("newest", "oldest", "frequency", "longest")
_SORT_KEY = {"frequency": "centre_hz", "longest": "-seconds"}
_MEDIA = ("has_spectrum", "has_clips")
_CLIP_SETS = "FROM viewer_derived.clip_set s"
_SPECTRA = f"{_CLIP_SETS} JOIN viewer_derived.spectrum p ON p.set_id=s.id"
_PICK_CLIPS = f"{_CLIP_SETS} WHERE s.recording=r.uid AND s.attempt IS NOT NULL"
_PICK_SPECTRUM = f"{_SPECTRA} WHERE s.recording=r.uid"
_CHOOSE_MEDIA = f"ORDER BY {catalogue._ORDER} LIMIT 1"


def _archive(request: Request) -> Row:
    sort = request.query_params.get("sort", "newest")
    if sort not in _SORTS:
        raise Problem("bad_filter", "Choose newest, oldest, frequency or longest order.")
    values: Row = {"sort": sort}
    for flag in _MEDIA:
        if flag in request.query_params:
            value = request.query_params[flag]
            if value not in ("0", "1"):
                raise Problem("bad_filter", f"Use {flag}=1 or {flag}=0.")
            values[flag] = value == "1"
    q = request.query_params.get("q", "").strip()
    if len(q) > 100 or "\0" in q:
        raise Problem("bad_filter", "Use at most 100 characters of text to search recordings.")
    if match := re.fullmatch(r"([0-9]{1,14}(?:\.[0-9]{1,6})?)\s*(mhz|hz)?", q.lower()):
        frequency = Decimal(match[1]) * (1 if match[2] == "hz" else 1_000_000)
        if frequency != int(frequency) or not 0 < frequency < 10**15:
            raise Problem("bad_number", "Give a positive centre frequency in MHz or whole Hz.")
        values["q_hz"] = int(frequency)
    elif re.fullmatch(
        r"[\da-fA-F]{32}|[\da-fA-F]{8}(?:-[\da-fA-F]{4}){3}-[\da-fA-F]{12}", q, re.ASCII
    ):
        values["q_uid"] = UUID(q)
    elif re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", q):
        try:
            day = datetime.fromisoformat(q).replace(tzinfo=UTC)
            values |= {"q_start": day, "q_end": day + timedelta(days=1)}
        except ValueError, OverflowError:
            raise Problem("bad_time", "Give a date such as 2025-01-01.") from None
    elif q:
        values["q_text"] = q
    return values | _archive_place(sort, request.query_params.get("after"))


def _archive_place(sort: str, after: str | None) -> Row:
    if after is None or sort == "newest":
        return _place(after)
    try:
        tag, value, position = after.split("|", 2)
        if tag != sort or (value and sort == "oldest"):
            raise ValueError
        if sort == "frequency" and value:
            number = int(value)
            if not -(2**63) <= number < 2**63:
                raise ValueError
        elif sort == "longest" and value:
            number = float(value)
            if not math.isfinite(number):
                raise ValueError
        else:
            number = 0
        return _place(position) | {"null_key": not value, "after_key": number}
    except ValueError, OverflowError:
        raise Problem("bad_place", "This place in the list cannot be read.") from None


def _archive_cursor(row: Row, sort: str) -> str:
    position = f"{stamp(row['start'])}_{row['uid'].hex}"
    if sort == "newest":  # Keep existing cursors readable.
        return position
    key = row["centre_hz"] if sort == "frequency" else row["seconds"] if sort == "longest" else None
    if key is not None and sort == "longest":
        key = -key
    return f"{sort}|{'' if key is None else key}|{position}"


def _archive_order(values: Row) -> tuple[str, str]:
    sort = values["sort"]
    order = "start DESC,uid DESC" if sort == "newest" else "start,uid"
    if key := _SORT_KEY.get(sort):
        prefix = f"({key} IS NULL),coalesce({key},0),"
        order = prefix + order
        key_type = "real" if sort == "longest" else "bigint"
        edge = f"({prefix}start,uid)>(%(null_key)s,%(after_key)s::{key_type},%(after_t)s,%(after_uid)s)"
    else:
        side = "<" if sort == "newest" else ">"
        edge = f"(start,uid){side}(%(after_t)s,%(after_uid)s)"
    return order, edge if "after_t" in values else "true"


def _recording_search(values: Row, receiver: str) -> str:
    for name, clause in (
        ("q_uid", "uid=%(q_uid)s"),
        ("q_hz", "centre_hz=%(q_hz)s"),
        ("q_start", "start>=%(q_start)s AND start<%(q_end)s"),
        (
            "q_text",
            f"(strpos(lower({receiver}),lower(%(q_text)s))>0 OR strpos(lower(stage),lower(%(q_text)s))>0)",
        ),
    ):
        if name in values:
            return clause
    return "true"


async def _retained(conn: AsyncConnection, values: Row) -> str:
    """Filter on the same selected sets as the badges, without opening files or counting clips."""
    clauses = []
    for name, table, candidates, selected in (
        (
            "has_spectrum",
            "spectrum",
            f"SELECT s.recording {_SPECTRA} WHERE s.state='available' AND p.state='available'",
            f"SELECT s.state='available' AND p.state='available' {_PICK_SPECTRUM} {_CHOOSE_MEDIA}",
        ),
        (
            "has_clips",
            "clip",
            f"SELECT s.recording {_CLIP_SETS} WHERE s.attempt IS NOT NULL AND s.state='available' AND s.clips>0",
            f"""SELECT s.state='available' AND EXISTS(SELECT FROM viewer_derived.clip c
                    WHERE c.set_id=s.id AND c.state='available') {_PICK_CLIPS} {_CHOOSE_MEDIA}""",
        ),
    ):
        if name not in values:
            continue
        needed = ("viewer_derived.clip_set", f"viewer_derived.{table}")
        if await refresh.existing(conn, *needed) != set(needed):
            if values[name]:
                return "false"
            continue
        if values[name]:
            # A semi-join can start with the sparse retained inventory, then look up by
            # recording UID. The indexed set/clip lookups only confirm the selected copies.
            clauses.extend((f"r.uid IN ({candidates})", f"({selected})"))
        else:
            clauses.append(f"NOT coalesce(({selected}),false)")
    return " AND ".join(clauses) or "true"


async def _coverage(conn: AsyncConnection, rows: list[Row]) -> dict[UUID, Row] | None:
    """Describe the selected catalogued copies, not which files this request can open."""
    tables = (
        "viewer_derived.clip_set",
        "viewer_derived.clip",
        "viewer_derived.clip_skip",
        "viewer_derived.spectrum",
    )
    if not rows or await refresh.existing(conn, *tables) != set(tables):
        return None
    found = await _rows(
        conn,
        f"""SELECT r.uid,s.id,s.state,s.published,s.clips,c.bytes,c.available,k.skipped,
                p.spectrum FROM unnest(%(uids)s::uuid[]) r(uid)
            LEFT JOIN LATERAL (SELECT id,state,published,clips {_PICK_CLIPS} {_CHOOSE_MEDIA}) s ON true
            LEFT JOIN LATERAL (SELECT coalesce(sum(bytes),0)::bigint AS bytes,
                count(*) FILTER (WHERE state='available' AND s.state='available') AS available
                FROM viewer_derived.clip WHERE set_id=s.id) c ON true
            LEFT JOIN LATERAL (SELECT jsonb_agg(jsonb_build_array(detail,short,items)) AS skipped
                FROM (SELECT detail,short,sum(items)::bigint AS items FROM viewer_derived.clip_skip
                    WHERE set_id=s.id GROUP BY detail,short) reasons) k ON true
            LEFT JOIN LATERAL (SELECT jsonb_build_object('published',s.published,
                    'state',CASE s.state WHEN 'available' THEN p.state ELSE s.state END,
                    'bytes',p.bytes+p.index_bytes) AS spectrum
                {_PICK_SPECTRUM} {_CHOOSE_MEDIA}) p ON true""",
        {"uids": [row["uid"] for row in rows]},
    )
    out = {}
    for row in found:
        clips = None
        if row["id"] is not None:
            skipped: Counter[str] = Counter()
            for detail, short, count in row["skipped"] or ():
                code, _ = catalogue.meaning(detail, short)
                reason = {"too_weak": "weak", "sampled": "busy"}.get(code, code)
                if code == "excluded":
                    reason = short if short in ("band", "format") else "excluded"
                skipped[reason] += count
            clips = {
                "state": row["state"],
                "published": row["published"],
                "count": row["clips"] or 0,
                "bytes": row["bytes"],
                "available": row["available"],
                "skipped": dict(skipped),
            }
        out[row["uid"]] = {"clips": clips, "spectrum": row["spectrum"]}
    return out


async def _page(
    request: Request, values: Row, limit: int, coverage: bool
) -> tuple[list[Row], list[Row], Row, dict[UUID, Row] | None]:
    """The next recordings, their plans and the age of the data, from one snapshot."""
    async with _open(request) as conn:
        order, edge = _archive_order(values)
        retained = await _retained(conn, values)
        if values.get("state"):
            query = f"""SELECT * FROM {await _described(conn)} r WHERE {_where(values)}
                AND {_recording_search(values, "receiver")} AND {edge} AND {retained}
                ORDER BY {order} LIMIT %(limit)s"""
        else:
            # Don't run the per-recording loader/status/row-count subqueries on the archive
            # just to order it. Only the small result page needs those details.
            query = f"""WITH picked AS MATERIALIZED (
                SELECT r.* FROM radio.recording r WHERE {_where(values, "radio")}
                AND {_recording_search(values, "radio")} AND {edge} AND {retained}
                ORDER BY {order} LIMIT %(limit)s
            ) SELECT * FROM {await _described(conn, "picked")} d ORDER BY {order}"""
        rows = await _rows(conn, query, {**values, "limit": limit})
        covers = await _coverage(conn, rows[: limit - 1]) if coverage else None
        return rows, await _plans_of(conn, rows), await refresh.status(conn), covers


async def show_list(request: Request) -> JSONResponse:
    """Search and list recordings. Give "after" back for the next page.

    Filters are from, to, min_seconds, max_seconds, low and high (of the centre, in hertz), rate,
    receiver, stage and state. For the state "media_missing" the files are looked for, so a reply
    can hold fewer than were asked for. "unchecked" counts recordings whose storage did not answer.
    coverage=1 adds the selected catalogued media to each returned recording.
    """
    _only(request, *_FILTERS, "coverage", "q", "sort", *_MEDIA)
    coverage = request.query_params.get("coverage")
    if coverage not in (None, "1"):
        raise Problem("bad_filter", "Use coverage=1 to include media coverage.")
    limit = _limit(request)
    values = _filters(request) | _archive(request)
    looking = values["state"] == "media_missing"
    if looking:
        del values["state"]
    # The limit counts missing recordings. Check one normal page of candidates in
    # one go, even for Home's short list. Continue after the last one considered.
    size = _MOST if looking else limit
    rows, plans, status, covers = await _page(request, values, size + 1, coverage == "1")
    more, rows = len(rows) > size, rows[:size]
    media = await _media(request, [row["uid"] for row in rows]) if looking and rows else {}
    found: list[Row] = []
    last, unchecked = None, 0
    for row in rows:
        if len(found) == limit:
            more = True
            break
        last = row
        shown = _public(row, plans)
        if coverage:
            shown["coverage"] = covers[row["uid"]] if covers is not None else None
        if looking:
            shown["media"] = media[shown["recording"]]
            if shown["media"]["state"] != "media_missing":
                unchecked += shown["media"]["state"] not in ("none", "available")
                continue
            shown["states"].append("media_missing")
        found.append(shown)
    after = _archive_cursor(last, values["sort"]) if more and last else None
    return JSONResponse({**status, "recordings": found, "after": after, "unchecked": unchecked})


async def show_latest_night(request: Request) -> JSONResponse:
    """Return the latest night with a recording, no later than the given local date.

    A night runs from 18:00 to 08:00 the next day, rounded out to whole UTC hours for
    the counts. A recording ending in the daytime can only belong to the preceding night
    or an earlier one. For each recording, only its last possible night and the one before
    can win: if it misses both, it cannot have started early enough to reach an older night.
    """
    _only(request, "last", "zone")
    given = request.query_params.get("last", "")
    try:
        last = date.fromisoformat(given)
        if last.isoformat() != given or not 1 < last.year < 9999:
            raise ValueError
    except ValueError as error:
        raise Problem("bad_date", "Give the last night as a date, such as 2025-01-01.") from error
    try:
        zone = ZoneInfo(request.query_params.get("zone", "")).key
    except (ValueError, OSError, KeyError) as error:
        raise Problem("bad_zone", "Choose a time zone such as Europe/London.") from error
    async with _open(request) as conn:
        [row] = await _rows(
            conn,
            """WITH spans AS (
                SELECT start,start+coalesce(seconds,0)*interval '1 second' AS finish
                FROM radio.recording
            )
            SELECT max(n.day) AS night FROM spans
            CROSS JOIN LATERAL (
                SELECT least(%(last)s,(greatest(start,finish) AT TIME ZONE %(zone)s)::date) AS day
            ) latest
            CROSS JOIN LATERAL (VALUES (latest.day),(latest.day-1)) n(day)
            CROSS JOIN LATERAL (
                SELECT date_trunc('hour',(n.day+time '18:00') AT TIME ZONE %(zone)s,'UTC') AS lo,
                    date_trunc('hour',((n.day+1+time '08:00') AT TIME ZONE %(zone)s)
                        + interval '1 hour' - interval '1 microsecond','UTC') AS hi
            ) bounds
            WHERE start<hi AND (start>=lo OR finish>lo)""",
            {"last": last, "zone": zone},
        )
    return JSONResponse({"night": row["night"].isoformat() if row["night"] else None})


async def show_choices(request: Request) -> JSONResponse:
    """List the receivers, stages and sample rates that recordings have."""
    async with _open(request) as conn:
        [row] = await _rows(
            conn,
            """SELECT array_agg(DISTINCT radio) FILTER (WHERE radio IS NOT NULL) AS receivers,
                array_agg(DISTINCT stage) FILTER (WHERE stage IS NOT NULL) AS stages,
                array_agg(DISTINCT rate) FILTER (WHERE rate IS NOT NULL) AS rates
            FROM radio.recording""",
        )
    return JSONResponse({**{name: value or [] for name, value in row.items()}, "states": STATES})


def _joined(spans: Iterable[tuple[datetime, datetime]], least: int = 1) -> list[Row]:
    """The times that at least so many of these spans cover."""
    edges = sorted((at, step) for a, b in spans if a < b for at, step in ((a, 1), (b, -1)))
    deep, start, out = 0, None, []
    for i, (at, step) in enumerate(edges):
        deep += step
        if i + 1 < len(edges) and edges[i + 1][0] == at:
            continue
        if deep >= least and start is None:
            start = at
        elif deep < least and start is not None:
            out.append({"start": start, "end": at})
            start = None
    return out


def _gaps(
    covered: list[Row], start: datetime, end: datetime, plans: list[Row], sure: bool
) -> list[Row]:
    """Times without a recording of one receiver, cut where its schedule changes.

    "sure" is false while a recording waits for its import. Its time is not known before that, so
    nothing planned can be called "not recorded" yet.
    """
    empty, at = [], start
    for span in [*covered, {"start": end, "end": end}]:
        if span["start"] - at >= _BREAK:
            empty.append((at, span["start"]))
        at = max(at, span["end"])
    out = []
    for a, b in empty:
        cuts = sorted({a, b, *(t for p in plans for t in (p["start"], p["end"]) if a < t < b)})
        for left, right in pairwise(cuts):
            over = [p for p in plans if p["start"] <= left and p["end"] >= right]
            meant = next((p for p in over if p["low_hz"] is not None), None)
            if meant:
                state = "not_recorded" if sure else "not_loaded"
            else:
                state = "idle" if over else "unknown"
            gap = {"start": stamp(left), "end": stamp(right), "state": state}
            out.append({**gap, "plan": _public_plan(meant) if meant else None})
    return out


async def show_timeline(request: Request) -> JSONResponse:
    """Show each receiver between "from" and "to": its recordings, gaps and overlaps.

    The list filters apply except for missing audio, which requires checking the files.
    Only an unfiltered timeline shows gaps. A recording left out is not a gap.
    """
    _only(request, *(_FILTERS - {"limit", "after"}))
    values = _filters(request)
    start, end = values["from"], values["to"]
    if not start or not end:
        raise Problem("bad_time", "Give both a start and an end.")
    if end - start > _LONGEST:
        raise Problem("too_long", "A timeline holds 8 days at most.")
    if values["state"] == "media_missing":
        raise Problem("bad_state", "Only the list can check for missing audio files.")
    filtered = bool(set(request.query_params) - {"from", "to"})
    async with _open(request) as conn:
        [clock] = await _rows(conn, "SELECT now() AS now")
        rows = await _rows(
            conn,
            f"""SELECT * FROM {await _described(conn)} d WHERE {_where(values)}
            ORDER BY start,uid LIMIT %(most)s""",
            {**values, "most": _SPANS + 1},
        )
        lately = await _rows(
            conn,
            """SELECT DISTINCT radio AS receiver FROM radio.recording
            WHERE start<%(end)s AND start>=%(recent)s""",
            {"end": end, "recent": start - _RECENT},
        )
        plans = await _plans(conn, start, end)
        status = await refresh.status(conn)
        sure = not status["loading"]
        if not filtered and sure and (jobs := await _jobs(conn)):
            [waiting] = await _rows(
                conn, f"SELECT EXISTS(SELECT FROM {jobs} j WHERE loaded IS NULL)"
            )
            sure = not waiting["exists"]
    more, rows = len(rows) > _SPANS, rows[:_SPANS]
    # The future is not a gap, and neither is what was left out of this reply.
    until = min(end, clock["now"], *([rows[-1]["start"]] if more else []))
    spans: dict[str | None, list[tuple[datetime, datetime]]] = defaultdict(list)
    for row in rows:
        spans[row["receiver"]].append(
            (max(start, row["start"]), min(end, _end(row) or row["start"]))
        )
    known = {row["receiver"] for row in rows}
    if not filtered:
        known.update(row["receiver"] for row in (*lately, *plans))
    receivers = []
    for name in sorted(known, key=lambda name: (name is None, name or "")):
        own = [plan for plan in plans if plan["receiver"] == name]
        gaps = (
            _gaps(_joined(spans[name]), start, until, own, sure)
            if not filtered and until > start
            else []
        )
        receivers.append({"receiver": name, "gaps": gaps})
    overlaps = _joined((span for each in spans.values() for span in each), least=2)
    return JSONResponse(
        {
            **status,
            "from": stamp(start),
            "to": stamp(end),
            "until": stamp(max(start, until)),
            "receivers": receivers,
            "recordings": [_public(row, plans) for row in rows],
            "overlaps": [{name: stamp(at) for name, at in span.items()} for span in overlaps],
            "filtered": filtered,
            "more": more,
        }
    )


def _token(text: str | None) -> str | None:
    """The kind of an error. Other text can hold a path or a value, so it is not passed on."""
    if text is None:
        return None
    return text if re.fullmatch("[A-Za-z]{1,40}", text) else "Other"


def _public_job(row: Row) -> Row:
    return {
        "job": row["source"],
        "recording": row["uid"].hex if row["uid"] else None,
        "start": stamp(row["start"]) if row["start"] else None,
        "seconds": row["seconds"] or None,
        "state": row["state"],
        "attempt": row["attempt"],
        "crashes": row["crashes"] or 0,
        "seen": stamp(row["heartbeat"]) if row["heartbeat"] else None,
        "loaded": stamp(row["loaded"]) if row["loaded"] else None,
        "technical": {
            "worker": row["node"],
            "error": _token(row["error"]),
            "import_error": _token(row["load_error"]),
        },
    }


# Newest heartbeat first, then jobs without one. A single ascending tuple also serves as a cursor.
_JOB_ORDER = """array_position(%(order)s::text[],j.state),
    coalesce(-extract(epoch FROM j.heartbeat),'Infinity'),j.source"""


def _job_place(text: str) -> Row:
    try:
        state, seen, source = text.split("|")
        beat = datetime.fromisoformat(seen) if seen else None
        if state in JOBS and re.fullmatch("[0-9a-f]{64}", source) and (not beat or beat.tzinfo):
            return {"state_at": state, "seen_at": beat, "source_at": source}
    except ValueError:
        pass
    raise Problem("bad_place", "This place in the processing queue cannot be read.")


async def _found_jobs(conn: AsyncConnection, where: LiteralString, values: Row) -> list[Row]:
    jobs = await _jobs(conn)
    if not jobs:
        return []
    source, uid = "", "NULL::uuid AS uid,NULL::timestamptz AS start"
    if await refresh.existing(conn, "radio.harvest_source"):
        uid = "r.uid,r.start"
        source = """LEFT JOIN radio.harvest_source h ON h.source=j.source
            LEFT JOIN radio.recording r ON r.id=h.recording_id"""
    later = ""
    if "source_at" in values:
        later = f"""AND ({_JOB_ORDER}) > (array_position(%(order)s::text[],%(state_at)s::text),
            coalesce(-extract(epoch FROM %(seen_at)s::timestamptz),'Infinity'),%(source_at)s)"""
    return await _rows(
        conn,
        f"""SELECT j.*,{uid} FROM {jobs} j {source} WHERE {where} {later}
        ORDER BY {_JOB_ORDER} LIMIT %(limit)s""",
        {**values, "order": list(JOBS)},
    )


async def show_jobs(request: Request) -> JSONResponse:
    """List the processing jobs, those with a problem first, and how many are in each state.

    A job that was never imported has no recording yet, so its time is not known.
    Give "after" back to continue in queue order. A job can change state between pages.
    """
    _only(request, "state", "limit", "after")
    state, limit = _choice(request, JOBS), _limit(request)
    values: Row = {"state": state, "limit": limit + 1}
    if "after" in request.query_params:
        values |= _job_place(request.query_params["after"])
    async with _open(request) as conn:
        status = await refresh.status(conn)
        rows = await _found_jobs(
            conn,
            "(%(state)s::text IS NULL OR j.state=%(state)s)",
            values,
        )
        counts: list[Row] = []
        queue = "none"
        if jobs := await _jobs(conn):
            counts = await _rows(conn, f"SELECT state,count(*) AS jobs FROM {jobs} j GROUP BY 1")
            [held] = await _rows(
                conn,
                f"""SELECT EXISTS(SELECT FROM radio.harvest_control c WHERE c.node='' AND c.mode<>'resume'
                    AND EXISTS(SELECT FROM {jobs} j WHERE j.plan=c.plan AND j.state='queued'))""",
            )
            queue = "paused" if held["exists"] else "open"
    total = Counter({row["state"]: row["jobs"] for row in counts})
    page = [_public_job(row) for row in rows[:limit]]
    after = None
    if len(rows) > limit:
        last = page[-1]
        after = f"{last['state']}|{last['seen'] or ''}|{last['job']}"
    return JSONResponse(
        {
            **status,
            "queue": queue,
            "counts": {name: total[name] for name in JOBS},
            "jobs": page,
            "after": after,
            "more": len(rows) > limit,
        }
    )


def _minutes(found: Iterable[int], seconds: float | None) -> list[list[float]]:
    """Minutes of a recording as spans in seconds from its start."""
    out: list[list[float]] = []
    for minute in sorted(found):
        first, last = minute * 60.0, minute * 60.0 + 60
        if seconds is not None:
            last = min(last, seconds)
        if last <= first:
            continue
        if out and out[-1][1] >= first:
            out[-1][1] = last
        else:
            out.append([first, last])
    return out


def _decoder(name: str) -> str:
    if name.startswith("listen-"):
        return f"Listen for {title(name[7:])}"
    if name.startswith("packet-"):
        return f"Read {title(name[7:])} packets"
    return title(name)


_COUNTS = ("passed", "failed", "checked_words", "frames")
_METRICS = (*_COUNTS, "skipped_minutes", "peak_db")
_TOTALS = (
    ",".join(f"sum({name}) AS {name}" for name in _COUNTS)
    + """,
    max(peak_db) FILTER (WHERE abs(peak_db)<'Infinity'::real) AS peak_db"""
)


async def _decoders(conn: AsyncConnection, row: Row) -> list[Row]:
    unknown = ",".join(f"NULL::bigint AS {name}" for name in _METRICS)
    readings = f"""(SELECT NULL::smallint AS decoder_id,0 AS channels,
        NULL::int[] AS searched,NULL::int[] AS found,{unknown} WHERE false)"""
    if await refresh.existing(conn, "radio.reading_minute"):
        readings = f"""(SELECT c.decoder_id,c.channels,m.searched,m.found,
                {",".join(f"m.{name}" for name in _METRICS)}
            FROM (SELECT decoder_id,count(*) AS channels FROM radio.reading
                WHERE recording_id=%(id)s GROUP BY 1) c
            LEFT JOIN (SELECT decoder_id,{_TOTALS},
                array_agg(DISTINCT minute) FILTER (WHERE state IN ('empty','found')) AS searched,
                array_agg(DISTINCT minute) FILTER (WHERE state='found') AS found,
                count(DISTINCT minute) FILTER (WHERE state='skipped') AS skipped_minutes
                FROM radio.reading_minute WHERE recording_id=%(id)s GROUP BY 1) m USING(decoder_id))"""
    rows = await _rows(
        conn,
        f"""SELECT d.name,d.version,coalesce(b.rows,0) AS rows,q.channels,q.searched,q.found,
            {",".join(f"q.{name}" for name in _METRICS)}
        FROM (SELECT * FROM radio.batch WHERE recording_id=%(id)s) b
        FULL JOIN {readings} q USING(decoder_id) JOIN radio.decoder d ON d.id=decoder_id
        ORDER BY rows DESC,d.name,d.version""",
        {"id": row["id"]},
    )
    out = []
    for one in rows:
        # A copy without coverage does not know what was searched, which is not the same as nothing.
        known = one["channels"] is not None
        spans = _minutes(one["searched"] or (), row["seconds"])
        out.append(
            {
                **{name: one[name] for name in ("name", "version", "rows", "channels", *_METRICS)},
                "title": _decoder(one["name"]),
                "searched": spans if known else None,
                "searched_seconds": sum(b - a for a, b in spans) if known else None,
                "found": _minutes(one["found"] or (), row["seconds"]) if known else None,
            }
        )
    return out


_DECODER_PAGE = 4096
# The reading_minute primary key. Include every field so that a single recording or channel
# can occupy several pages without either revisiting or skipping the boundary row.
_DECODER_KEY = ("recording_id", "freq_hz", "width_hz", "decoder_id", "minute")


def _decoder_place(text: str) -> Row:
    parts = text.split(":")
    if len(parts) == len(_DECODER_KEY) and all(
        re.fullmatch(r"-?[0-9]{1,19}", part) for part in parts
    ):
        values = tuple(map(int, parts))
        if all(-(2**63) <= n < 2**63 for n in values):
            return dict(zip(_DECODER_KEY, values, strict=True))
    raise Problem("bad_place", "This place in the decoder measurements cannot be read.")


async def show_decoders(request: Request) -> JSONResponse:
    """Summarise a bounded page of decoder measurements from the search copy."""
    _only(request, "after")
    after = request.query_params.get("after")
    values = _decoder_place(after) if after is not None else {}
    keys = ",".join(_DECODER_KEY)
    order = ",".join(f"{name} DESC" for name in _DECODER_KEY)
    placeholders = ",".join(f"%({name})s" for name in _DECODER_KEY)
    edge = f"WHERE ({keys})<({placeholders})" if values else ""
    async with _open(request) as conn:
        if not await refresh.existing(conn, "radio.reading_minute"):
            return JSONResponse({"decoders": [], "partial": bool(after), "after": None})
        # Materialise the index slice before grouping. Examples must come from this same slice,
        # not from a second read of a recording that can itself hold millions of measurements.
        rows = await _rows(
            conn,
            f"""WITH picked AS MATERIALIZED (
                SELECT {keys},state,peak_db,{",".join(_COUNTS)} FROM radio.reading_minute
                {edge} ORDER BY {order} LIMIT %(lookahead)s
            ), page AS MATERIALIZED (
                SELECT * FROM picked ORDER BY {order} LIMIT %(size)s
            ), totals AS (
                SELECT decoder_id,{_TOTALS},count(DISTINCT recording_id) AS recordings,
                    count(DISTINCT (recording_id,minute)) FILTER (WHERE state='skipped') AS skipped_minutes,
                    max(recording_id) FILTER (WHERE state='found') AS example FROM page GROUP BY 1
            ), examples AS (
                SELECT p.decoder_id,array_agg(DISTINCT p.minute) AS found
                FROM page p JOIN totals t ON t.decoder_id=p.decoder_id AND t.example=p.recording_id
                WHERE p.state='found' GROUP BY 1
            )
            SELECT t.*,d.name,d.version,r.uid,r.seconds,m.found,
                CASE WHEN (SELECT count(*) FROM picked)>%(size)s THEN
                    (SELECT concat_ws(':',{keys}) FROM page ORDER BY {keys} LIMIT 1) END AS after
            FROM totals t JOIN LATERAL (SELECT name,version FROM radio.decoder
                WHERE id=t.decoder_id LIMIT 1) d ON true
            LEFT JOIN LATERAL (SELECT uid,seconds FROM radio.recording
                WHERE id=t.example LIMIT 1) r ON true
            LEFT JOIN examples m ON m.decoder_id=t.decoder_id
            ORDER BY d.name,d.version""",
            values | {"size": _DECODER_PAGE, "lookahead": _DECODER_PAGE + 1},
        )
    decoders = []
    for row in rows:
        passed, failed = row["passed"], row["failed"]
        checks = 0 if passed is None or failed is None else passed + failed
        decoders.append(
            {
                **{name: row[name] for name in ("name", "version", "recordings", *_METRICS)},
                "title": _decoder(row["name"]),
                "error_rate": failed / checks if checks else None,
                "recording": row["uid"].hex if row["uid"] else None,
                "found": _minutes(row["found"] or (), row["seconds"]),
            }
        )
    next_page = rows[0]["after"] if rows else None
    return JSONResponse(
        {"decoders": decoders, "partial": bool(after or next_page), "after": next_page}
    )


def _settings(row: Row) -> Row:
    """What is known about how it was recorded. The names of files are left out."""
    capture = row["capture"] if isinstance(row["capture"], dict) else {}
    names = ("format", "gain", "pass_name", "visit", "part", "usable_hz", "scale", "dropped")
    out = {n: v if isinstance(v := capture.get(n), str | int | float) else None for n in names}
    gaps = capture.get("gaps")
    if isinstance(gaps, list) and row["rate"]:
        lost = [_whole(gap[1]) for gap in gaps if isinstance(gap, list) and len(gap) == 2]
        out |= {"breaks": len(gaps), "lost_seconds": sum(n or 0 for n in lost) / row["rate"]}
    return out


async def show_one(request: Request) -> JSONResponse:
    """Show one recording: its settings, plan, decoders with the time each covered, and errors."""
    uid = ids.recording(request.path_params["uid"])
    async with _open(request) as conn:
        rows = await _rows(
            conn, f"SELECT * FROM {await _described(conn)} d WHERE uid=%(uid)s", {"uid": uid}
        )
        if not rows:
            raise Problem("no_recording", "This recording is not in the search copy.", 404)
        [row] = rows
        jobs, runs = [], []
        if await refresh.existing(conn, "radio.harvest_source"):
            jobs = await _found_jobs(conn, "r.uid=%(uid)s", {"uid": uid, "limit": 1})
            runs = await _rows(
                conn,
                """SELECT i.details->>'result' AS result,i.details->>'version' AS version,
                    i.details->>'started' AS started,i.details->>'ended' AS ended
                FROM radio.import_run i JOIN radio.harvest_source h ON h.source=i.source
                WHERE h.recording_id=%(id)s ORDER BY i.run_id DESC LIMIT 20""",
                {"id": row["id"]},
            )
        covers = await _coverage(conn, rows)
        return JSONResponse(
            {
                **await refresh.status(conn),
                **_public(row, await _plans_of(conn, rows)),
                "coverage": covers[uid] if covers is not None else None,
                "settings": _settings(row),
                "decoders": await _decoders(conn, row),
                "job": _public_job(jobs[0]) if jobs else None,
                "runs": runs,
            }
        )


_WINDOW = ("first", "stop", "low", "high")
_BANDS = "freq_hz + width_hz/2.0 > %(low)s AND freq_hz - width_hz/2.0 < %(high)s"
_RANGE_LIMIT = 1000
_CHANNEL_LIMIT = 32
_POINT_LIMIT = 256


def _window(request: Request) -> Row:
    _only(request, *_WINDOW)
    if not request.query_params:
        return {"first": 0.0, "stop": math.inf, "low": 0.0, "high": math.inf}
    try:
        first, stop, low, high = (float(request.query_params.get(n, "")) for n in _WINDOW)
        if (
            all(map(math.isfinite, (first, stop, low, high)))
            and 0 <= first < stop
            and 0 <= low < high
        ):
            return dict(zip(_WINDOW, (first, stop, low, high), strict=True))
    except ValueError:
        pass
    raise Problem("bad_window", "Give first and stop in recording seconds and low and high in Hz.")


async def _measurement_target(conn: AsyncConnection, request: Request) -> Row:
    uid = ids.recording(request.path_params["uid"])
    rows = await _rows(conn, "SELECT id,rate FROM radio.recording WHERE uid=%(uid)s", {"uid": uid})
    if not rows:
        raise Problem("no_recording", "This recording is not in the search copy.", 404)
    return rows[0]


async def show_metadata_ranges(request: Request) -> JSONResponse:
    """Time and frequency geometry only, without reasons, decoded fields or samples."""
    values = _window(request)
    async with _open(request) as conn:
        target = await _measurement_target(conn, request)
        rows = []
        if target["rate"] and await refresh.existing(conn, "radio.metadata_range"):
            rows = await _rows(
                conn,
                f"""SELECT freq_hz,width_hz,first,stop FROM radio.metadata_range
                WHERE recording_id=%(id)s AND {_BANDS} AND stop>first AND width_hz>0
                AND stop > %(first)s*%(rate)s AND first < %(stop)s*%(rate)s
                ORDER BY freq_hz,width_hz,first,stop LIMIT %(limit)s""",
                values | target | {"limit": _RANGE_LIMIT + 1},
            )
    return JSONResponse({"ranges": rows[:_RANGE_LIMIT], "more": len(rows) > _RANGE_LIMIT})


async def show_channel_levels(request: Request) -> JSONResponse:
    """Sample at most 256 measured windows per channel, never interpolate between windows."""
    values = _window(request)
    async with _open(request) as conn:
        target = await _measurement_target(conn, request)
        rows = []
        if await refresh.existing(conn, "radio.channel_level"):
            rows = await _rows(
                conn,
                f"""SELECT c.freq_hz,c.width_hz,m.total,m.points FROM radio.channel_level c
                CROSS JOIN LATERAL (
                    SELECT max(total) AS total,jsonb_agg(jsonb_build_object(
                        'first_s',first_s,'last_s',last_s,
                        'noise',CASE WHEN noise>0 AND noise<'Infinity'::real THEN noise END,
                        'mean',CASE WHEN abs(mean)<'Infinity'::real THEN mean END,
                        'peak',CASE WHEN abs(peak)<'Infinity'::real THEN peak END) ORDER BY n) AS points
                    FROM (SELECT w.*,row_number() OVER (ORDER BY first_s,last_s,position) AS n,
                        count(*) OVER () AS total
                        FROM unnest(c.first_s,c.last_s,c.noise,c.mean,c.peak) WITH ORDINALITY
                            w(first_s,last_s,noise,mean,peak,position)
                        WHERE first_s>=0 AND last_s>first_s AND last_s<'Infinity'::real
                            AND last_s>%(first)s AND first_s<%(stop)s) numbered
                    WHERE total<=%(points)s OR n=total
                        OR mod(n-1,(total-2)/(%(points)s-1)+1)=0
                ) m WHERE c.recording_id=%(id)s AND {_BANDS} AND c.width_hz>0 AND m.total IS NOT NULL
                ORDER BY c.freq_hz,c.width_hz LIMIT %(limit)s""",
                values | target | {"limit": _CHANNEL_LIMIT + 1, "points": _POINT_LIMIT},
            )
    return JSONResponse({"channels": rows[:_CHANNEL_LIMIT], "more": len(rows) > _CHANNEL_LIMIT})


async def show_media(request: Request) -> JSONResponse:
    """Say whether the stored audio of these recordings is there. Repeat "recording" for each."""
    _only(request, "recording")
    asked = [ids.recording(text) for text in request.query_params.getlist("recording")]
    if not 0 < len(asked) <= _MOST:
        raise Problem("bad_recording", f"Give from 1 to {_MOST} recordings.")
    media = await _media(request, list(dict.fromkeys(asked)))
    return JSONResponse({"checked": stamp(datetime.now(UTC)), "media": media})


async def show_first(request: Request) -> JSONResponse:
    """List identities that were heard for the first time between "from" and "to"."""
    _only(request, "from", "to", "limit")
    (start, end), limit = _span(request), _limit(request)
    async with _open(request) as conn:
        rows = await _rows(
            conn,
            """SELECT p.scheme,p.value,min(p.first_t) AS first FROM radio.party p
            WHERE p.first_t>=%(start)s AND p.first_t<%(end)s AND NOT EXISTS (
                SELECT FROM radio.party earlier WHERE earlier.scheme=p.scheme
                AND earlier.value=p.value AND earlier.first_t<%(start)s)
            GROUP BY p.scheme,p.value ORDER BY first DESC,p.scheme,p.value LIMIT %(limit)s""",
            {"start": start, "end": end, "limit": limit + 1},
        )
        found = [
            {
                "id": str(ids.Identity(row["scheme"], row["value"])),
                "scheme": row["scheme"],
                "value": row["value"],
                "name": None,
                "first": stamp(row["first"]),
            }
            for row in rows[:limit]
        ]
        # From the edits themselves, so that a name is never older than the last edit.
        if await refresh.existing(conn, "viewer.name"):
            names = await _rows(
                conn,
                "SELECT identity,name FROM viewer.name WHERE identity=ANY(%(ids)s) ORDER BY at",
                {"ids": [one["id"] for one in found]},
            )
            given = {row["identity"]: row["name"] for row in names}
            for one in found:
                one["name"] = given.get(one["id"])
        status = await refresh.status(conn)
    return JSONResponse({**status, "identities": found, "more": len(rows) > limit})


async def show_live(request: Request) -> JSONResponse:
    """Say whether the live radio service accepts a connection. Saved data does not need it."""
    address = urlsplit(request.app.state.settings.live)
    state = "not_set"
    if address.hostname:
        try:
            async with asyncio.timeout(2):
                _, writer = await asyncio.open_connection(
                    address.hostname, address.port or (443 if address.scheme == "https" else 80)
                )
            writer.close()
            state = "available"
        except OSError:  # a time limit is one too
            state = "off"
    return JSONResponse({"live": {"state": state, "checked": stamp(datetime.now(UTC))}})


routes = [
    Route("/recordings", show_list),
    Route("/recordings/latest-night", show_latest_night),
    Route("/recordings/choices", show_choices),
    Route("/recordings/timeline", show_timeline),
    Route("/recordings/jobs", show_jobs),
    Route("/recordings/media", show_media),
    Route("/recordings/first-heard", show_first),
    Route("/recordings/live", show_live),
    Route("/recordings/decoders", show_decoders),
    Route("/recordings/{uid}/metadata-ranges", show_metadata_ranges),
    Route("/recordings/{uid}/channel-levels", show_channel_levels),
    Route("/recordings/{uid}", show_one),
]
