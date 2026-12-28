"""Find checked satellite pictures and serve only newly encoded pixels."""

from __future__ import annotations

import hashlib
import io
import json
import struct
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from PIL import Image, ImageOps
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from airsweeper.viewer import content, files, ids, refresh
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.paging import stamp
from airsweeper.viewer.refresh.pictures import MOST_EDGE, MOST_PIXELS
from airsweeper.viewer.settings import Root
from airsweeper.web.message_feed import PNG

if TYPE_CHECKING:
    from collections.abc import Mapping

MOST_BYTES = 16 << 20
PAGE = 12
_RUNS = 64
_TABLE = "viewer_derived.picture"
_FIELDS = "a.key,a.recording,a.t,a.frequency,a.source,a.version,a.channel,a.width,a.height,a.frames"
# A load can withdraw a picture before the worker sees it. Never serve an old reference then.
_CURRENT = f"""FROM viewer_derived.picture a
    JOIN radio.event e ON e.id=a.event AND e.event_key=a.key
    JOIN radio.recording r ON r.id=e.recording_id AND r.uid=a.recording
    LEFT JOIN radio.call c ON c.event_id=e.id
    WHERE NOT {content.ENCRYPTED} AND e.checked='passed' AND e.kind='frame'
      AND e.fields->'decoded'->>'image'=a.filename"""


async def _rows(conn: AsyncConnection, query: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(query.encode(), params)
        return await cur.fetchall()


def _published(row: dict[str, Any]) -> dict[str, Any]:
    return {**row, "recording": row["recording"].hex, "t": stamp(row["t"])}


def _no_picture() -> Problem:
    return Problem("no_picture", "No decoded picture belongs to that item.", 404)


def _place(request: Request) -> tuple[UUID, str]:
    recording = ids.recording(request.path_params["recording"])
    key = ids.item(request.path_params["key"])
    if len(key) != 64:
        raise Problem("bad_picture_key", "A picture needs the full item key.")
    return recording, key


async def gallery(request: Request) -> JSONResponse:
    """List recent decoded pictures, newest first, by public item and recording."""
    params = request.query_params
    before = ()
    if "after" in params:
        try:
            edge = json.loads(params["after"])
        except (ValueError, RecursionError) as error:
            raise Problem("bad_place", "Give the picture key and recording as JSON.") from error
        if (
            not isinstance(edge, dict)
            or edge.keys() != {"key", "recording"}
            or not all(isinstance(value, str) for value in edge.values())
            or "key" in params
            or "recording" in params
        ):
            raise Problem("bad_place", "Give one picture key and recording.")
        before = (ids.recording(edge["recording"]), ids.item(edge["key"]))
    elif "key" in params or "recording" in params:
        before = (ids.recording(params.get("recording", "")), ids.item(params.get("key", "")))
    async with request.app.state.db.read() as conn:
        found = []
        if await refresh.existing(conn, _TABLE):
            older = (
                """AND (a.t,a.key,a.recording)<(SELECT t,key,recording
                FROM viewer_derived.picture WHERE recording=%s AND key=%s)"""
                if before
                else ""
            )
            found = await _rows(
                conn,
                f"""SELECT {_FIELDS} {_CURRENT} {older}
                    ORDER BY a.t DESC,a.key DESC,a.recording DESC LIMIT %s""",
                (*before, PAGE + 1),
            )
    items = [_published(row) for row in found[:PAGE]]
    after = {k: items[-1][k] for k in ("key", "recording")} if len(found) > PAGE else None
    return JSONResponse(
        {
            "items": items,
            "after": after,
            "complete": after is None,
            "at": stamp(datetime.now(UTC)),
            "through": items[-1]["t"] if items else None,
        }
    )


async def runs(request: Request) -> JSONResponse:
    """List the available processing runs and channels for the picture's capture."""
    place = _place(request)
    async with request.app.state.db.read() as conn:
        if not await refresh.existing(conn, _TABLE):
            raise _no_picture()
        found = await _rows(
            conn,
            f"""SELECT {_FIELDS},a.lines,a.first {_CURRENT} AND a.recording=%s AND a.key=%s""",
            place,
        )
        if not found:
            raise _no_picture()
        [main] = found
        first = main.pop("first")
        same = "a.first=%s" if first is not None else "a.first IS NULL AND a.t=%s"
        others = await _rows(
            conn,
            f"""SELECT {_FIELDS},a.lines {_CURRENT} AND a.recording=%s AND a.key<>%s
            AND a.source=%s AND a.frequency=%s AND {same}
            ORDER BY a.t DESC,a.key DESC LIMIT %s""",
            (
                *place,
                main["source"],
                main["frequency"],
                main["t"] if first is None else first,
                _RUNS,
            ),
        )
    return JSONResponse(
        {
            "items": [_published(main), *map(_published, others[: _RUNS - 1])],
            "complete": len(others) < _RUNS,
            "at": stamp(datetime.now(UTC)),
        }
    )


def _invalid() -> Problem:
    return Problem("invalid_picture", "The stored picture is too large, damaged or not a PNG.", 422)


def _clean(data: bytearray, size: tuple[int, int], view: str, preview: bool) -> bytes:
    if not (
        0 < size[0] <= MOST_EDGE and 0 < size[1] <= MOST_EDGE and size[0] * size[1] <= MOST_PIXELS
    ):
        raise _invalid()
    try:
        with Image.open(io.BytesIO(data), formats=("PNG",)) as image:
            if image.size != size or getattr(image, "is_animated", False):
                raise _invalid()
            image.verify()
        with Image.open(io.BytesIO(data), formats=("PNG",)) as image:
            if "A" in image.getbands() or "transparency" in image.info:
                # Do not reveal the RGB values hidden by transparent pixels.
                with image.convert("RGBA") as rgba:
                    clean = Image.new("RGB", size)
                    clean.paste(rgba, mask=rgba.getchannel("A"))
            else:
                clean = image.convert("RGB")
        if preview:
            clean.thumbnail((360, 240))
        if view == "light":
            clean = ImageOps.grayscale(clean)
        if view == "heat":
            clean = ImageOps.colorize(ImageOps.grayscale(clean), "#151b3a", "#fff4ac", "#bd3849")
        clean.info.clear()
        output = io.BytesIO()
        clean.save(output, "PNG", compress_level=1)
        if output.tell() > MOST_BYTES:
            raise _invalid()
        return output.getvalue()
    except (
        Image.DecompressionBombError,
        OSError,
        SyntaxError,
        ValueError,
        EOFError,
        IndexError,
        struct.error,
    ):
        raise _invalid() from None


def _load(root: Root, row: Mapping[str, Any], view: str, preview: bool, step: files.Step) -> bytes:
    name = row["filename"]
    if not PNG.fullmatch(name):  # a derived row alone is not permission to open a path
        raise _invalid()
    data = bytearray()
    try:
        files._scan(root.folder, (name,), MOST_BYTES, step, data.extend)
    except Problem as problem:
        if files._code(problem) == "file_unreadable":
            raise _invalid() from None
        raise
    step()
    if hashlib.sha256(data).hexdigest() + ".png" != name:
        raise _invalid()
    return _clean(data, (row["width"], row["height"]), view, preview)


async def _reference(request: Request, recording: UUID, key: str) -> dict[str, Any] | None:
    async with request.app.state.db.read() as conn:
        if not await refresh.existing(conn, _TABLE):
            return None
        found = await _rows(
            conn,
            f"""SELECT a.filename,a.width,a.height {_CURRENT} AND a.recording=%s AND a.key=%s""",
            (recording, key),
        )
    return found[0] if found else None


async def _pixels(request: Request, row: dict[str, Any], view: str, preview: bool) -> bytes:
    state = request.app.state
    if not (root := state.settings.roots.get("pictures")):
        raise Problem("no_folder", "No picture storage folder is set.", 503)
    if not hasattr(state, "picture_files"):
        state.picture_files = files.Lane()
    return await state.picture_files.run(lambda step: _load(root, row, view, preview, step))


async def availability(request: Request, recording: UUID, key: str) -> dict[str, str]:
    """Say what can be shown of an item's picture without exposing its filename."""
    row = await _reference(request, recording, key)
    if not row:
        return {"state": "never", "message": "No picture belongs to this item."}
    try:
        await _pixels(request, row, "colour", True)
    except Problem as problem:
        code = files._code(problem)
        state = {
            "no_folder": "not_available",
            "storage_offline": "offline",
            "storage_missing": "offline",
            "storage_busy": "waiting",
            "file_missing": "missing",
        }.get(code, "damaged")
        return {"state": state, "message": str(problem)}
    return {"state": "available"}


async def image(request: Request) -> Response:
    """Read a picture by public item and recording; validate and return a clean PNG."""
    recording, key = _place(request)
    view, preview = (
        request.query_params.get("view", "colour"),
        request.query_params.get("preview", "0"),
    )
    if view not in ("colour", "light", "heat") or preview not in ("0", "1"):
        raise Problem(
            "bad_picture_view", "Choose Colour, Light or Heat and say whether to preview it."
        )
    if not (row := await _reference(request, recording, key)):
        raise _no_picture()
    png = await _pixels(request, row, view, preview == "1")
    return Response(png, media_type="image/png", headers={"cache-control": "private, no-store"})


routes = [
    Route("/pictures", gallery),
    Route("/pictures/{recording}/{key}", runs),
    Route("/pictures/{recording}/{key}/image", image),
]
