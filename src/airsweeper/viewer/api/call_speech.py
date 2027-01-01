"""The bounded worklist behind a Calls speech filter and a Coverage drill-down."""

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

from airsweeper.viewer import refresh, speech_status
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
_HITS = """SELECT e.id,coalesce(m.conversation,'call '||e.id) AS name
    FROM unnest(%(_units)s::bigint[],%(_keys)s::text[],%(_recordings)s::uuid[]) u(id,key,recording)
    CROSS JOIN LATERAL (SELECT * FROM event WHERE id=u.id AND kind='call' AND event_key=u.key OFFSET 0) e
    JOIN recording r ON r.id=e.recording_id AND r.uid=u.recording
    LEFT JOIN {members} m ON m.call=e.id WHERE {where} ORDER BY e.t DESC,e.uid DESC,r.uid DESC"""


@dataclass(frozen=True)
class _Asked:
    model: str
    state: str | None
    version: str | None
    below: float | None


def _selector(value: Any) -> _Asked:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError) as error:
            raise Problem("bad_filter", "speech must be a JSON object.") from error
    if not isinstance(value, dict) or value.keys() - {"model", "state", "version", "score_below"}:
        raise Problem("bad_filter", "speech takes model, state, version and score_below.")
    model, state, version, below = (
        value.get(key) for key in ("model", "state", "version", "score_below")
    )
    if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", model):
        raise Problem("bad_filter", "Choose one speech model.")
    if "state" in value and state not in speech_status.STATES:
        raise Problem("bad_filter", "Choose a speech queue state.")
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
        unit = self.units[event]
        score = self.quality.get(event)
        return {"model": unit.model, "state": unit.state} | (
            {"version": score[0], "score": score[1]} if score else {}
        )


async def _work(conn: AsyncConnection, asked: _Asked, given: Filter) -> _Work:
    await conn.execute("SET LOCAL jit=off")
    projection = await speech_status.project(conn)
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


def _same(work: _Work, marker: Any) -> None:
    if marker is not None and marker != work.marker:
        raise Problem("list_expired", "The speech worklist changed. Load it again.", 410)


def _offset(work: _Work, after: str | None, view: str) -> int:
    if after is None:
        return 0
    found = re.fullmatch(r"([a-f0-9]{32})\.([1-9][0-9]{0,4})\.(rows|cards)", after)
    if not found or found[3] != view:
        raise Problem("list_expired", "Load the speech worklist from the start.", 410)
    _same(work, found[1])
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
        work = await _work(conn, asked, given)
        start = _offset(work, params.get("after"), view)
        end = start + limit
        if view == "rows":
            ids = [row["id"] for row in work.hits[start:end]]
            items = await search._items(conn, work.match, ids, previews=False)
            for event, row in zip(ids, items, strict=True):
                row.update(speech=work.reading(event), sound=work.units[event].playable)
            total = len(work.hits)
        else:
            groups = list(work.groups)[start:end]
            items = await conversations._cards(
                conn, work.match, work.members, dict.fromkeys(groups), previews=False
            )
            by_ref = {(unit.key, unit.recording): event for event, unit in work.units.items()}
            for name, card in zip(groups, items, strict=True):
                group = work.groups[name]
                units = [work.units[event] for event in reversed(group)]
                card.update(
                    speech=work.reading(by_ref[card["key"], card["recording"]]),
                    sound=any(unit.playable for unit in units),
                    transcribed=sum(unit.state == "done" for unit in units),
                    members=[
                        {"key": u.key, "recording": u.recording, "sound": u.playable} for u in units
                    ],
                    matching=len(units),
                )
            total = len(work.groups)
        state = await refresh.status(conn)
    for row in items:
        row["title"] = row["title"] or title(row["type"])
    after = f"{work.marker}.{end}.{view}" if end < total else None
    return JSONResponse(
        {
            **state,
            "view": view,
            "read": read,
            "filter": given.json(),
            "titles": {name: title(name) for name in given.types},
            "items": items,
            "total": total,
            "marker": work.marker,
            "after": after,
            "sort": "newest",
            "complete": after is None,
            "searched_back_to": None,
            "captured": True,
            "last_recorded": None,
            "indexing": False,
            "empty": "no_matches" if not total else None,
            "notes": work.match.notes,
        }
    )


async def count(request: Request, *, arrivals: bool = False) -> JSONResponse:
    asked, given, _, view = _request(request.query_params)
    async with _open(request) as conn:
        work = await _work(conn, asked, given)
        marker = request.query_params.get("marker")
        if arrivals and marker is None:
            raise Problem("bad_filter", "Give the marker of the speech worklist.")
        _same(work, marker)
    if arrivals:
        return JSONResponse({"count": 0, "state": "exact"})
    return JSONResponse(
        {
            "count": len(work.hits) if view == "rows" else len(work.groups),
            "state": "exact",
            "after": None,
        }
    )


async def freeze(request: Request, body: _Row) -> JSONResponse:
    if body.keys() - {"q", "zone", "mode", "filter", "marker", "speech", "view"}:
        raise Problem(
            "bad_filter", "A speech selection takes the same filter and marker as its page."
        )
    asked, given, _, _ = _request(body)
    async with tables(request.app.state.db.edit()) as conn:
        await _there(conn)
        work = await _work(conn, asked, given)
        _same(work, body.get("marker"))
        selection, items = await bulk.freeze(
            conn,
            "e.kind='call' AND e.id=ANY(%(ids)s::bigint[])",
            {"ids": [row["id"] for row in work.hits]},
        )
    return JSONResponse({"selection": str(selection), "items": items, "filter": given.json()})
