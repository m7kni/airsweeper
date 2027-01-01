"""The Calls speech worklist and its indexed archive-scale state drill-down."""

import hmac
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection
from starlette.requests import Request
from starlette.responses import JSONResponse

from airsweeper.viewer import paging, refresh, speech_status
from airsweeper.viewer.api.changes import tables
from airsweeper.viewer.api.search import _filter, _limit, _there
from airsweeper.viewer.api.summary import _open
from airsweeper.viewer.edits import bulk
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.names import title
from airsweeper.viewer.query import conversations, search
from airsweeper.viewer.query import match as matching
from airsweeper.viewer.query.filter import Filter

_Row = dict[str, Any]
_BUCKET = "generation=%(_generation)s AND model=%(_model)s AND state=%(_state)s"
_ARCHIVE_FREEZE_LIMIT = 1_000
_HITS = """SELECT e.id,coalesce(m.conversation,'call '||e.id) AS name
    FROM unnest(%(_units)s::bigint[],%(_keys)s::text[],%(_recordings)s::uuid[]) u(id,key,recording)
    CROSS JOIN LATERAL (SELECT * FROM event WHERE id=u.id AND kind='call' AND event_key=u.key OFFSET 0) e
    JOIN recording r ON r.id=e.recording_id AND r.uid=u.recording
    LEFT JOIN {members} m ON m.call=e.id WHERE {where} ORDER BY e.t DESC,e.uid DESC,r.uid DESC"""


@dataclass(frozen=True)
class _Asked:
    model: str
    state: speech_status.SpeechState | None
    version: str | None
    below: float | None
    generation: UUID | None = None


def _selector(value: Any) -> _Asked:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError) as error:
            raise Problem("bad_filter", "speech must be a JSON object.") from error
    if not isinstance(value, dict) or value.keys() - {
        "model",
        "state",
        "version",
        "score_below",
        "generation",
    }:
        raise Problem(
            "bad_filter", "speech takes model, state, version, score_below and generation."
        )
    model, version, below = (value.get(key) for key in ("model", "version", "score_below"))
    state = next((one for one in speech_status.STATES if one == value.get("state")), None)
    if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", model):
        raise Problem("bad_filter", "Choose one speech model.")
    if "state" in value and state is None:
        raise Problem("bad_filter", "Choose a speech queue state.")
    if "generation" in value:
        generation = value["generation"]
        if (
            not isinstance(generation, str)
            or not re.fullmatch(r"[a-f0-9]{32}", generation)
            or state is None
            or "score_below" in value
            or "version" in value
        ):
            raise Problem("bad_filter", "Choose one speech state with the archive generation.")
        return _Asked(model, state, None, None, UUID(generation))
    if "score_below" in value:
        if (
            type(below) not in (float, int)
            or not -1e39 <= below <= 1e39
            or not math.isfinite(below)
            or not isinstance(version, str)
            or not version.strip()
            or len(version) > 200
            or "\0" in version
            or state not in (None, "done")
        ):
            raise Problem(
                "bad_filter",
                "A review threshold needs a finite score and one model version, for done speech.",
            )
        return _Asked(model, "done", version, float(below))
    if "version" in value:
        raise Problem("bad_filter", "Use version with a review threshold.")
    return _Asked(model, state, None, None)


def _request(asked: Mapping[str, Any]) -> tuple[_Asked, Filter, list[_Row], str]:
    speech = _selector(asked["speech"])
    given, read = _filter(asked)
    if given.kinds not in ((), ("call",)):
        raise Problem("bad_filter", "Only calls are in the speech worklist.")
    # The word index can retain a previous reading. Do not use it to decide or explain these hits.
    if any(
        part.words
        or part.exclude_words
        or part.transcript_states
        or "transcript" in (*part.has, *part.exclude_has)
        for part in given.nodes()
    ):
        raise Problem(
            "bad_filter",
            "Use call filters, not transcript or word searches, with the speech worklist.",
        )
    view = asked.get("view", "cards")
    if view not in ("cards", "rows"):
        raise Problem("bad_filter", "Use cards or rows for view.")
    return speech, given, read, view


@dataclass
class _Work:
    hits: list[_Row]
    groups: dict[str, list[int]]
    units: dict[int, speech_status.SpeechUnit]
    quality: dict[int, tuple[str, float]]
    members: str
    match: matching.Match
    marker: str

    def reading(self, event: int) -> _Row:
        return _reading(self.units[event], self.quality.get(event))


async def _work(conn: AsyncConnection, asked: _Asked, given: Filter) -> _Work:
    await conn.execute("SET LOCAL jit=off")
    projection = await speech_status.project(conn, derived=False)
    if projection.state == "too_large":
        raise Problem(
            "speech_too_large", "This copy is too large for a complete speech worklist.", 409
        )
    if projection.state != "current" or asked.model not in projection.models:
        raise Problem("speech_unavailable", "This speech model's worklist is not available.", 503)
    units = [
        u
        for u in projection.units
        if u.model == asked.model and (not asked.state or u.state == asked.state)
    ]
    by_event = {unit.event: unit for unit in units}
    match = await matching.compile(conn, replace(given, kinds=("call",)), now=datetime.now(UTC))
    members = await conversations._members(conn)
    hits = (
        await search._dicts(
            conn,
            _HITS.format(members=members, where=match.where),
            match.params
            | {
                "_units": [u.event for u in units],
                "_keys": [u.key for u in units],
                "_recordings": [UUID(u.recording) for u in units],
            },
        )
        if units
        else []
    )
    quality = await speech_status.quality(conn, asked.model, [by_event[row["id"]] for row in hits])
    if asked.below is not None:
        hits = [
            row
            for row in hits
            if (score := quality.get(row["id"]))
            and score[0] == asked.version
            and score[1] < asked.below
        ]
    groups: dict[str, list[int]] = {}
    for row in hits:
        groups.setdefault(row["name"], []).append(row["id"])
    # No row number leaves the server. A continuation or selection must name the same live set.
    scope = [(row["name"], by_event[row["id"]], quality.get(row["id"])) for row in hits]
    marker = search._sign("speech worklist", given, repr((asked, scope)))
    match.add(f"e.id=ANY({match.value([row['id'] for row in hits])}::bigint[])")
    return _Work(hits, groups, by_event, quality, members, match, marker)


def _expired() -> Problem:
    return Problem(
        "list_expired", "The speech worklist changed. Load it again from the start.", 410
    )


def _same(wanted: str, marker: Any) -> None:
    if marker is not None and marker != wanted:
        raise _expired()


@dataclass(frozen=True)
class _Archive:
    generation: UUID
    model: str
    state: speech_status.SpeechState
    total: int
    marker: str

    def params(self) -> _Row:
        return {"_generation": self.generation, "_model": self.model, "_state": self.state}

    def cursor(self, given: Filter, place: paging._Place) -> str:
        at = "archive." + paging._seal(place)
        return at + "." + search._sign(self.marker, given, at)

    def anchor(self, given: Filter, after: str) -> paging._Place:
        found = re.fullmatch(r"(archive\.[A-Za-z0-9_-]{1,150})\.([a-f0-9]{32})", after)
        if not found or not hmac.compare_digest(
            found[2], search._sign(self.marker, given, found[1])
        ):
            raise _expired()
        return paging._open(found[1].removeprefix("archive."))


async def _archive(
    conn: AsyncConnection, asked: _Asked, given: Filter, view: str
) -> _Archive | None:
    # Coverage and Operations link to these exact units, not a group of cards.
    # The general Calls filter still has its existing bounded, live contract.
    if (
        view != "rows"
        or not asked.state
        or asked.below is not None
        or given not in (Filter(), Filter(kinds=("call",)))
    ):
        if asked.generation is not None:
            raise Problem("bad_filter", "An archive generation lists calls by speech state only.")
        return None
    published = await speech_status.archive(conn)
    generation = published.generation if published else None
    if asked.generation is not None and asked.generation != generation:
        raise Problem(
            "list_expired", "The speech totals changed. Open the list again from the totals.", 410
        )
    if published is None or generation is None:
        return None
    if asked.model not in published.models:
        raise Problem("speech_unavailable", "This speech model's worklist is not available.", 503)
    marker = search._sign("speech archive", given, repr((generation, asked.model, asked.state)))
    return _Archive(
        generation, asked.model, asked.state, published.total(asked.model, asked.state), marker
    )


async def _archive_page(
    conn: AsyncConnection, archive: _Archive, given: Filter, after: str | None, limit: int
) -> tuple[list[_Row], str | None, list[str]]:
    params = archive.params() | {"_take": limit + 1}
    before = ""
    if after is not None:
        anchor = archive.anchor(given, after)
        params |= {"_t": anchor.t, "_uid": anchor.uid, "_recording": anchor.recording}
        before = "AND (t,uid,recording)<(%(_t)s,%(_uid)s,%(_recording)s)"
    found_rows = await (
        await conn.execute(
            f"""SELECT event,key,t,uid,recording FROM viewer_derived.speech_unit
            WHERE {_BUCKET} {before} ORDER BY t DESC,uid DESC,recording DESC LIMIT %(_take)s""",
            params,
        )
    ).fetchall()
    batch = found_rows[:limit]
    live = await speech_status.recheck(conn, archive.model, [row[0] for row in batch])
    units = [
        unit
        for event, key, _, _, recording in batch
        if (unit := live.get(event))
        and (unit.state, unit.key, unit.recording) == (archive.state, key, recording.hex)
    ]
    match = await matching.compile(conn, replace(given, kinds=("call",)), now=datetime.now(UTC))
    items = await search._items(conn, match, [u.event for u in units], previews=False)
    quality = await speech_status.quality(conn, archive.model, units)
    for unit, row in zip(units, items, strict=True):
        row.update(speech=_reading(unit, quality.get(unit.event)), sound=unit.playable)
    following = None
    if len(found_rows) > limit:
        _, _, t, uid, recording = batch[-1]
        following = archive.cursor(given, paging._Place(0, t, uid, recording))
    notes = [*match.notes]
    if len(units) != len(batch):
        notes.append("Calls that no longer match are omitted. The total is from the last recount.")
    return items, following, notes


def _reading(unit: speech_status.SpeechUnit, score: tuple[str, float] | None) -> _Row:
    return {"model": unit.model, "state": unit.state} | (
        {"version": score[0], "score": score[1]} if score else {}
    )


def _offset(work: _Work, after: str | None, view: str) -> int:
    if after is None:
        return 0
    found = re.fullmatch(r"([a-f0-9]{32})\.([1-9][0-9]{0,4})\.(rows|cards)", after)
    if not found or found[3] != view:
        raise Problem("list_expired", "Load the speech worklist from the start.", 410)
    _same(work.marker, found[1])
    return int(found[2])


async def page(request: Request) -> JSONResponse:
    params = request.query_params
    asked, given, read, view = _request(params)
    if params.get("sort", "newest") != "newest" or any(
        key in params for key in ("during", "offset", "messages")
    ):
        raise Problem(
            "bad_filter", "The speech worklist uses newest first, without during or offset."
        )
    limit = _limit(request)
    async with _open(request) as conn:
        archive = await _archive(conn, asked, given, view)
        after = params.get("after")
        if archive is not None:
            items, after, notes = await _archive_page(conn, archive, given, after, limit)
            total, marker = archive.total, archive.marker
        else:
            if after and after.startswith("archive."):
                raise _expired()
            work = await _work(conn, asked, given)
            start = _offset(work, after, view)
            items, total = await _live_page(conn, work, view, start, start + limit)
            marker, notes = work.marker, work.match.notes
            end = start + limit
            after = f"{marker}.{end}.{view}" if end < total else None
        state = await refresh.status(conn)
    for row in items:
        row["title"] = row["title"] or title(row["type"])
    return JSONResponse(
        {
            **state,
            "view": view,
            "read": read,
            "filter": given.json(),
            "titles": {name: title(name) for name in given.types},
            "items": items,
            "total": total,
            "marker": marker,
            "after": after,
            "sort": "newest",
            "complete": after is None,
            "searched_back_to": None,
            "captured": True,
            "last_recorded": None,
            "indexing": False,
            "empty": "no_matches" if not total else None,
            "notes": notes,
        }
    )


async def _live_page(
    conn: AsyncConnection, work: _Work, view: str, start: int, end: int
) -> tuple[list[_Row], int]:
    if view == "rows":
        ids = [row["id"] for row in work.hits[start:end]]
        items = await search._items(conn, work.match, ids, previews=False)
        for event, row in zip(ids, items, strict=True):
            row.update(speech=work.reading(event), sound=work.units[event].playable)
        return items, len(work.hits)
    groups = list(work.groups)[start:end]
    cards = await conversations._cards(
        conn, work.match, work.members, dict.fromkeys(groups), previews=False
    )
    by_ref = {(unit.key, unit.recording): event for event, unit in work.units.items()}
    for name, card in zip(groups, cards, strict=True):
        units = [work.units[event] for event in reversed(work.groups[name])]
        card.update(
            speech=work.reading(by_ref[card["key"], card["recording"]]),
            sound=any(unit.playable for unit in units),
            transcribed=sum(unit.state == "done" for unit in units),
            members=[{"key": u.key, "recording": u.recording, "sound": u.playable} for u in units],
            matching=len(units),
        )
    return cards, len(work.groups)


async def count(request: Request, *, arrivals: bool = False) -> JSONResponse:
    asked, given, _, view = _request(request.query_params)
    async with _open(request) as conn:
        marker = request.query_params.get("marker")
        if arrivals and marker is None:
            raise Problem("bad_filter", "Give the marker of the speech worklist.")
        archive = await _archive(conn, asked, given, view)
        if archive is not None:
            _same(archive.marker, marker)
            total = archive.total
        else:
            work = await _work(conn, asked, given)
            _same(work.marker, marker)
            total = len(work.hits) if view == "rows" else len(work.groups)
    if arrivals:
        return JSONResponse({"count": 0, "state": "exact"})
    return JSONResponse(
        {
            "count": total,
            "state": "exact",
            "after": None,
        }
    )


async def freeze(request: Request, body: _Row) -> JSONResponse:
    if body.keys() - {"q", "zone", "mode", "filter", "marker", "speech", "view"}:
        raise Problem(
            "bad_filter", "A speech selection takes the same filter and marker as its page."
        )
    asked, given, _, view = _request(body)
    async with tables(request.app.state.db.edit()) as conn:
        await _there(conn)
        archive = await _archive(conn, asked, given, view)
        if archive is None:
            work = await _work(conn, asked, given)
            _same(work.marker, body.get("marker"))
            selection, items = await bulk.freeze(
                conn,
                "e.kind='call' AND e.id=ANY(%(ids)s::bigint[])",
                {"ids": [row["id"] for row in work.hits]},
            )
        else:
            _same(archive.marker, body.get("marker"))
            if archive.total > _ARCHIVE_FREEZE_LIMIT:
                raise Problem(
                    "speech_too_large",
                    "This speech worklist is too large to select all at once.",
                    409,
                )
            rows = await conn.execute(
                f"""SELECT event FROM viewer_derived.speech_unit WHERE {_BUCKET} LIMIT %(_take)s""",
                archive.params() | {"_take": _ARCHIVE_FREEZE_LIMIT},
            )
            where, params = speech_status.freeze_bucket(
                archive.model, [event async for (event,) in rows], archive.generation, archive.state
            )
            selection, items = await bulk.freeze(conn, where, params)
            if items != archive.total:
                raise _expired()
    return JSONResponse({"selection": str(selection), "items": items, "filter": given.json()})
