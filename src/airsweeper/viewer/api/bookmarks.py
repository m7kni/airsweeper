"""Saved raw measurements. A bookmark owns no samples and never grants access to a clip."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from airsweeper.viewer import ids
from airsweeper.viewer.api.changes import body, tables
from airsweeper.viewer.api.signal import _named, _sent, _signals
from airsweeper.viewer.edits import items, store
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.media.signal import Cleared, Where
from airsweeper.viewer.paging import stamp


def _require(ok: bool) -> None:
    if not ok:
        raise Problem("bad_bookmark", "Give a valid view and selection inside each retained clip.")


def _where(one: dict[str, Any]) -> Where:
    return Where(
        one["recording"],
        freq_hz=one["frequency"],
        first=one["first"],
        samples=one["samples"],
        clip=one["clip"],
        guard=one["key"],
    )


def _fits(view: dict[str, Any], clip: dict[str, Any]) -> bool:
    half = min(clip["rate_hz"], clip["usable_hz"]) / 2
    centre = clip["centre_hz"]
    return (
        not clip["partly_silent"]
        and clip["state"] == "available"
        and clip["first"] <= view["first"]
        and view["first"] + view["samples"] <= clip["first"] + clip["samples"]
        and centre - half <= view["low"] < view["high"] <= centre + half
        and centre - half < view["frequency"] < centre + half
    )


async def _check(request: Request, one: Any) -> None:
    numbers = {"frequency", "first", "samples", "low", "high", "start", "stop", "lower", "upper"}
    names = {"recording", "key", "clip"}
    _require(isinstance(one, dict) and one.keys() == numbers | names | {"symbols", "contrast"})
    _require(all(isinstance(one[k], str) for k in names))
    ids.recording(one["recording"])
    if one["key"]:
        _require(len(ids.item(one["key"])) == 64)
    _require(bool(re.fullmatch("[0-9a-f]{32}", one["clip"])))
    _require(all(type(one[k]) is int and 0 <= one[k] < 10**15 for k in numbers))
    n, contrast = one["symbols"], one["contrast"]
    _require(n is None or (type(n) is int and 1 <= n <= 4096))
    _require(type(contrast) in (float, int) and 0.4 <= contrast <= 2.5)
    _require(one["frequency"] > 0)
    first, end = one["first"], one["first"] + one["samples"]
    _require(first <= one["start"] < one["stop"] <= end)
    _require(one["low"] <= one["lower"] < one["upper"] <= one["high"])
    offered = await _signals(request).clips(_where(one))
    for clip in offered["clips"]:
        if clip["clip"] == one["clip"]:
            _require(_fits(one, clip))
            return
    raise Problem("clip_changed", "This raw clip is no longer available.", 409)


async def save(request: Request) -> JSONResponse:
    """Save one or two measured windows with their cursors, locks and a note."""
    value = await body(request)
    _require(value.keys() == {"views", "locks", "note"})
    views, locks, note = value["views"], value["locks"], value["note"]
    _require(isinstance(note, str) and len(note) <= 2000 and "\0" not in note)
    _require(isinstance(views, list) and 1 <= len(views) <= 2)
    _require(
        isinstance(locks, dict)
        and locks.keys() in ({"time", "width", "contrast"}, {"time", "span", "width", "contrast"})
        and all(type(v) is bool for v in locks.values())
    )
    for one in views:
        await _check(request, one)
    public = str(uuid4())
    async with tables(request.app.state.db.edit()) as conn:
        # Keep both public keys in the normal relinking machinery. Never shift the sample clocks.
        wanted = [(one["key"], ids.recording(one["recording"])) for one in views if one["key"]]
        if wanted and not (await items.locate(conn, wanted)).keys() >= set(wanted):
            raise Problem("no_item", store.GONE, 404)
        await store.save(conn, store.Edit("bookmark", value, public), [None])
    return JSONResponse({"id": public})


async def listed(request: Request) -> JSONResponse:
    """List saved measurements and comparisons, newest first, without opening their clips."""
    given = request.query_params
    names = [name for name, _ in given.multi_items()]
    if set(names) - {"limit", "after"} or len(names) != len(set(names)):
        raise Problem("bad_bookmark_page", "Give limit and after at most once.")
    text = given.get("limit", "50")
    if not re.fullmatch(r"[0-9]{1,3}", text) or not 1 <= int(text) <= 100:
        raise Problem("bad_bookmark_page", "List between 1 and 100 bookmarks at a time.")
    limit = int(text)
    before, subject = None, None
    if (after := given.get("after")) is not None:
        try:
            moment, split, public = after.partition("_")
            if not split or len(moment) > 40 or len(public) != 36:
                raise ValueError
            before, subject = datetime.fromisoformat(moment), str(UUID(public))
            if before.tzinfo is None:
                raise ValueError
        except ValueError, OverflowError:
            raise Problem(
                "bad_bookmark_page", "This place in the bookmark list cannot be read."
            ) from None
    async with tables(request.app.state.db.read()) as conn:
        rows = await (
            await conn.execute(
                """SELECT subject,at,value FROM viewer.edit
                WHERE kind='bookmark' AND source='hand' AND item IS NULL
                    AND (%s::timestamptz IS NULL OR (at,subject)<(%s,%s))
                ORDER BY at DESC,subject DESC LIMIT %s""",
                (before, before, subject, limit + 1),
            )
        ).fetchall()
    entries = [
        {
            "id": public,
            "at": stamp(at),
            "note": value["note"],
            "frequencies_hz": [one["frequency"] for one in value["views"]],
        }
        for public, at, value in rows[:limit]
    ]
    last = entries[-1] if len(rows) > limit else None
    return JSONResponse(
        {"bookmarks": entries, "after": f"{last['at']}_{last['id']}" if last else None}
    )


async def _load(request: Request) -> dict[str, Any]:
    async with tables(request.app.state.db.read()) as conn:
        row = await (
            await conn.execute(
                "SELECT value FROM viewer.edit WHERE kind='bookmark' AND subject=%s AND source='hand'",
                (request.path_params["public"],),
            )
        ).fetchone()
        if not row:
            raise Problem("no_bookmark", "This bookmark is not there.", 404)
        value = row[0]
        for one in value["views"]:
            if one["key"]:
                current = await (
                    await conn.execute(
                        """SELECT i.key FROM viewer.known_key k JOIN viewer.item i ON i.id=k.item
                    WHERE k.key=%s AND k.recording=%s ORDER BY k.link IS NOT NULL,k.link DESC LIMIT 1""",
                        (one["key"], ids.recording(one["recording"])),
                    )
                ).fetchone()
                if current:
                    one["key"] = current[0]
        return value


async def opened(request: Request) -> JSONResponse:
    """Read the saved view. Each trace and picture will check the clip afresh."""
    return JSONResponse(await _load(request))


async def metadata(request: Request) -> Response:
    """Download the selected side's SigMF metadata, annotated in samples of that clip."""
    value = await _load(request)
    side = request.path_params["side"]
    if side not in ("A", "B") or (side == "B" and len(value["views"]) != 2):
        raise Problem("no_side", "There is no such side of this bookmark.", 404)
    view = value["views"][0 if side == "A" else 1]

    def annotation(one: Cleared) -> dict[str, Any]:
        first, end = one.inside(view["start"], view["stop"])
        if first >= end or not _fits(view, one.public()):
            raise Problem("clip_changed", "These samples are no longer available.", 409)
        return {
            "core:sample_start": first,
            "core:sample_count": end - first,
            "core:freq_lower_edge": view["lower"],
            "core:freq_upper_edge": view["upper"],
            "core:label": f"Bookmark {side}",
            "core:comment": value["note"],
            "airsweeper:bookmark": request.path_params["public"],
            **({"airsweeper:symbols": view["symbols"]} if view["symbols"] else {}),
        }

    name, data = await _signals(request).meta(_where(view), annotation=annotation)
    return _sent(request, data, "application/json", _named(name))


routes = [
    Route("/bookmarks", listed),
    Route("/bookmarks", save, methods=["POST"]),
    Route("/bookmarks/{public}", opened),
    Route("/bookmarks/{public}/{side}/clip.sigmf-meta", metadata),
]
