"""Serve checked satellite and measured amateur pictures as newly encoded pixels."""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import struct
from collections import OrderedDict
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from threading import Lock
from typing import TYPE_CHECKING, Any
from uuid import UUID

from PIL import Image, ImageOps
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from airsweeper.picture_rules import (
    AMATEUR_CHECKED,
    AMATEUR_MEASURED,
    DATV_CHECK,
    MOST_BYTES,
    MOST_EDGE,
    MOST_PIXELS,
    PNG,
    PPM,
    SATELLITE_VARIANTS,
)
from airsweeper.viewer import content, files, ids, refresh
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.paging import stamp
from airsweeper.viewer.query import match
from airsweeper.viewer.settings import Root

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping

    from airsweeper.viewer.query import Filter

PAGE = 12
_RUNS = 64
_CHECKS = 128  # file versions per viewer process
_PREVIEWS = 32  # at most 360 by 240 pixels each, never full-size images
_TABLE = "viewer_derived.picture"
_FIELDS = """a.key,a.recording,a.t,a.frequency,a.source,a.version,a.channel,a.width,a.height,a.frames,
    e.snr_db,e.fields->'decoded'->'satellite' AS satellite,
    coalesce(e.fields->'decoded'->'norad',e.fields->'decoded'->'predicted_norad') AS norad,
    e.fields->'decoded'->'elevation_deg' AS elevation_deg"""
_FROM = """FROM viewer_derived.picture a
    CROSS JOIN LATERAL (SELECT * FROM radio.event WHERE id=a.event AND event_key=a.key OFFSET 0) e
    JOIN radio.recording r ON r.id=e.recording_id AND r.uid=a.recording
    JOIN radio.protocol p ON p.id=e.protocol_id JOIN radio.decoder d ON d.id=e.decoder_id
    LEFT JOIN radio.call c ON c.event_id=e.id"""
_MEASURED = ",".join(f"'{mode}'" for mode in AMATEUR_MEASURED)
_CHECKED = ",".join(f"'{mode}'" for mode in AMATEUR_CHECKED)
# A load can withdraw a picture before the worker sees it. Never serve an old reference then.
_ADMITTED = f"""NOT {content.ENCRYPTED} AND (
      (e.checked='passed' AND e.kind='frame' AND a.filename LIKE '%%.png'
       AND e.fields->'decoded'->>'image'=a.filename)
      OR ((d.name='listen_amateur' OR (d.name='listen-wefax' AND p.name='wefax'))
       AND p.name=lower(a.source) AND a.filename LIKE '%%.ppm'
       AND e.fields->'decoded'->>'type'=p.name
       AND e.fields->'decoded'->>'file'=a.filename
       AND e.fields->'decoded'->>'sha256'=left(a.filename,64)
       AND ((e.kind='signal' AND p.name IN ({_MEASURED})
             AND e.fields->'decoded'->>'certainty'='measured')
          OR (e.kind='frame' AND e.checked='passed' AND p.name IN ({_CHECKED})
             AND e.fields->>'check'='{DATV_CHECK}'))))"""
_CURRENT = f"{_FROM} WHERE {_ADMITTED}"


async def _rows(
    conn: AsyncConnection, query: str, params: tuple[Any, ...] | dict[str, Any]
) -> list[dict[str, Any]]:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(query.encode(), params)
        return await cur.fetchall()


def _published(row: dict[str, Any]) -> dict[str, Any]:
    for field in ("satellite", "norad", "elevation_deg", "snr_db"):
        value = row.pop(field, None)
        if field == "satellite":
            if (
                isinstance(value, str)
                and len(value) <= 48
                and value.replace("-", "").replace(" ", "").isalnum()
            ):
                row[field] = value
        elif field == "norad":
            if str(value).isascii() and str(value).isdigit() and len(str(value)) <= 9:
                row[field] = int(value)
        elif type(value) in (float, int) and -1000 <= value <= 1000:
            row[field] = value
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


async def for_reports(
    conn: AsyncConnection, given: Filter, marker: int | None
) -> list[dict[str, Any]]:
    """Read up to eight checked satellite pictures independently of the report page size."""
    if not await refresh.existing(conn, _TABLE):
        return []
    fits = await match.compile(conn, given, marker)
    if fits.nothing:
        return []
    # Match the live event as well as the catalogue. Push the time bounds onto
    # picture_newest so a narrow range needn't walk other days of thumbnails.
    edges = []
    values = fits.params | {"satellite_types": list(SATELLITE_VARIANTS)}
    if given.start is not None:
        edges.append("AND a.t>=%(picture_start)s")
        values["picture_start"] = given.start
    if given.end is not None:
        edges.append("AND a.t<%(picture_end)s")
        values["picture_end"] = given.end
    rows = await _rows(
        conn,
        f"""SELECT a.key,a.recording,a.t,a.frequency,a.width,a.height,p.name AS type
            {_FROM} WHERE {_ADMITTED} AND e.kind='frame' AND p.name=ANY(%(satellite_types)s)
            AND e.t=a.t AND e.freq_hz=a.frequency {" ".join(edges)} AND ({fits.where})
            ORDER BY a.t DESC,a.key DESC,a.recording DESC LIMIT 8""",
        values,
    )
    return [_published(row) for row in rows]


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
    return Problem(
        "invalid_picture",
        "The stored picture is too large, damaged or in an unexpected format.",
        422,
    )


@contextmanager
def _decoded(data: bytearray, size: tuple[int, int], name: str) -> Generator[Image.Image]:
    """Check the reader's raster and decode only its pixels, preserving PNG transparency."""
    if not (
        0 < size[0] <= MOST_EDGE and 0 < size[1] <= MOST_EDGE and size[0] * size[1] <= MOST_PIXELS
    ):
        raise _invalid()
    if name.endswith(".ppm"):
        # The amateur reader writes exactly this P6 header and unpadded RGB pixels.
        header = f"P6\n{size[0]} {size[1]}\n255\n".encode()
        if not data.startswith(header) or len(data) != len(header) + 3 * size[0] * size[1]:
            raise _invalid()
        with closing(Image.frombytes("RGB", size, bytes(data[len(header) :]))) as raster:
            yield raster
        return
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
        with closing(clean):
            yield clean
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


@contextmanager
def _opened(root: Root, name: str, step: files.Step) -> Generator[tuple[int, os.stat_result]]:
    if not (
        PNG.fullmatch(name) or PPM.fullmatch(name)
    ):  # a derived row alone is not permission to open a path
        raise _invalid()
    fd = files._open(root.folder, (name,), step)
    try:
        step()
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise files._refused()
        if not 0 < info.st_size <= MOST_BYTES:
            raise _invalid()
        yield fd, info
    finally:
        os.close(fd)


def _read(fd: int, length: int, name: str, step: files.Step) -> bytearray:
    data = bytearray()
    while len(data) <= length:
        step()
        if not (part := os.read(fd, files.CHUNK)):
            break
        data.extend(part)
    if len(data) != length:
        raise files._changed()
    step()
    if hashlib.sha256(data).hexdigest() != name[:-4]:
        raise _invalid()
    return data


def _size(row: Mapping[str, Any]) -> tuple[int, int]:
    return row["width"], row["height"]


def _render(data: bytearray, size: tuple[int, int], name: str, view: str, preview: bool) -> bytes:
    with _decoded(data, size, name) as clean:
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


type _Source = tuple[str, tuple[int, int], files._Version]


class _PictureFiles(files.Lane):
    def __init__(self) -> None:
        super().__init__()
        self._lock = Lock()
        self._checks: OrderedDict[_Source, bool] = OrderedDict()
        self._previews: OrderedDict[tuple[_Source, str], bytes] = OrderedDict()

    def load(
        self, root: Root, row: Mapping[str, Any], view: str, preview: bool, step: files.Step
    ) -> bytes:
        name, size = row["filename"], _size(row)
        with _opened(root, name, step) as (fd, info):
            key = (name, size, files._version(info)), view
            if preview:
                with self._lock:
                    if cached := self._previews.get(key):
                        self._previews.move_to_end(key)
                        return cached
            data = _read(fd, info.st_size, name, step)
            if files._version(os.fstat(fd)) != files._version(info):
                raise files._changed()
        png = _render(data, size, name, view, preview)
        if preview:
            with self._lock:
                self._previews[key] = png
                self._previews.move_to_end(key)
                if len(self._previews) > _PREVIEWS:
                    self._previews.popitem(last=False)
        return png

    def check(self, root: Root, row: Mapping[str, Any], step: files.Step) -> None:
        """Check the source, never making a thumbnail just to answer availability."""
        name, size = row["filename"], _size(row)
        # Always open the current path, including on a hit. A missing file, a link or an
        # unavailable share must not be hidden by a cached answer.
        with _opened(root, name, step) as (fd, info):
            version = files._version(info)
            key = name, size, version
            with self._lock:
                valid = self._checks.get(key)
                if valid is not None:
                    self._checks.move_to_end(key)
            if valid is None:
                try:
                    with _decoded(_read(fd, info.st_size, name, step), size, name):
                        pass
                except Problem as problem:
                    if files._code(problem) != "invalid_picture":
                        raise
                    valid = False
                else:
                    valid = True
                # Only cache a content verdict for a stable version, never a storage failure.
                step()
                if files._version(os.fstat(fd)) != version:
                    raise files._changed()
                with self._lock:
                    self._checks[key] = valid
                    self._checks.move_to_end(key)
                    if len(self._checks) > _CHECKS:
                        self._checks.popitem(last=False)
            if not valid:
                raise _invalid()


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


def _storage(request: Request) -> tuple[Root, _PictureFiles]:
    state = request.app.state
    if not (root := state.settings.roots.get("pictures")):
        raise Problem("no_folder", "No picture storage folder is set.", 503)
    if not hasattr(state, "picture_files"):
        state.picture_files = _PictureFiles()
    return root, state.picture_files


async def availability(request: Request, recording: UUID, key: str) -> dict[str, str]:
    """Say what can be shown of an item's picture without exposing its filename."""
    row = await _reference(request, recording, key)
    if not row:
        return {"state": "never", "message": "No picture belongs to this item."}
    try:
        root, lane = _storage(request)
        await lane.run(lambda step: lane.check(root, row, step))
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
    root, lane = _storage(request)
    png = await lane.run(lambda step: lane.load(root, row, view, preview == "1", step))
    return Response(png, media_type="image/png", headers={"cache-control": "private, no-store"})


routes = [
    Route("/pictures", gallery),
    Route("/pictures/{recording}/{key}", runs),
    Route("/pictures/{recording}/{key}/image", image),
]
