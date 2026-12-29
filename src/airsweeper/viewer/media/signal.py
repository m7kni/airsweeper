"""Stored spectrum tiles, spectra and traces that are drawn from raw clips, and clips as SigMF files.

Before any samples are read, check every channel that the bytes could expose, not just the one
requested. Files of clip sets are checked against their manifest. An original can supply a short
cut when there is no set; its archive identity and frame sizes are checked when reading it.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import math
import os
import re
import sqlite3
import stat
import tarfile
import time
import zlib
from collections import OrderedDict
from collections.abc import AsyncGenerator, Callable, Generator, Iterable, Iterator
from compression import zstd
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from scipy import fft

from airsweeper import taxonomy
from airsweeper.catalogue import Catalogue, start_utc
from airsweeper.maintain import BLOCK_S, _MixDown
from airsweeper.maintain import annotations as survey_annotations
from airsweeper.sigmf import Meta
from airsweeper.storage import Folder
from airsweeper.viewer import content, files, ids, refresh
from airsweeper.viewer.db import Database
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.files import Space, Step
from airsweeper.viewer.media import catalogue, hidden
from airsweeper.viewer.media.catalogue import WHY, Clip, Spectrum
from airsweeper.viewer.media.survey_source import DB_LOW, DB_STEP, MAX_CUT, TILE, Archive, Waterfall
from airsweeper.viewer.paging import stamp
from airsweeper.viewer.settings import Root, Settings

SIZES = tuple(2**n for n in range(6, 17))
WINDOWS = ("hann", "hamming", "blackman", "rectangular")
MOST_OVERLAP = 0.95
MOST_AVERAGE = 4096
LEVELS = (-200.0, 20.0)  # dB. The least and the most that a level range may hold
LEAST_RANGE = 10.0  # dB
MOST_POINTS = 4096  # of a trace

MOST_CELLS = 1 << 21  # of one picture, with one byte each
_MEASURE_ROWS = 216  # minimum displayed height of the Measure plot
_DEFAULT_SIZE_LIMIT = 1024
_ROWS = 1024  # of a picture whose average is not given
_MOST_WORK = 1 << 26  # samples that go through a transform for one picture. An overlap counts again
_MOST_TRACE = 1 << 22  # samples of one trace, which are in memory together
_MOST_SECOND = 1 << 24  # samples of one zstd frame
_MOST_FRAME = 80 << 20  # bytes of one zstd frame
_MOST_CLIP = 1 << 40
_BATCH = 1 << 19  # samples between two looks at whether the request is still there
_DRAWN_AT_ONCE = 2
_TURN_SECONDS = 4.0
_CLEAR_SECONDS = 5.0
_COVER_SECONDS, _COVER_CLIPS = 1.0, 8  # viewport hints, not a file inventory
_PATIENCE = 3.0  # for work that also computes
_JOIN_SECONDS = 5.0  # for a stored spectrum that has to be made smaller
_READ_AT_ONCE = 2  # indexes. One can be large once it is read
_KEPT_INDEXES, _KEPT_CLIPS = 16, 512
_KEPT_PLACES = 1 << 18  # tiles of all kept indexes together, and the same for seconds of clips
_MOST_FRAMES = 1 << 16  # of one clip
_MOST_SILENT = 1 << 16  # silent parts that one reply lists
_BASE = 1 << 53  # larger than any sample number

# Why there is no picture from raw samples, beside the reasons of the catalogue.
_OUTSIDE = {"code": "outside", "message": "The raw clip does not reach this time or frequency."}
_FILE = ("file_missing", "folder_missing", "file_changed", "file_unreadable", "file_refused")
_LOST = {*_FILE, "bad_format"}


def _bad_format() -> Problem:
    return Problem("bad_format", "This file does not have the documented format.", 500)


def _why(code: str) -> dict[str, str]:
    return {"code": code, "message": WHY[code]}


def _said(problem: Problem) -> dict[str, str]:
    error = problem.body["error"]
    return {"code": str(error["code"]), "message": str(error["message"])}


def held(size: int) -> Space:
    """Memory for a reply, from the same share as audio. It is given back when nothing uses it."""
    try:
        return Space(size)
    except Problem:
        raise _busy() from None


def _busy() -> Problem:
    message = "Too many spectra or clips are being made or sent. Try again."
    return Problem("signal_busy", message, 503, retry=True)


def _state(state: str) -> None:
    """Refuse a file that the catalogue knows to be gone or changed."""
    if state == "missing":
        raise Problem("file_missing", "The file is no longer there.", 404)
    if state != "available":
        raise files._changed()


# What a caller asks for


@dataclass(frozen=True, slots=True)
class Where:
    """An item, or a stretch of a recording on one frequency. "clip" picks one of several clips."""

    recording: str
    item: str = ""
    freq_hz: int = 0
    first: int | None = None  # samples of the recording. Without them, an item means its whole clip
    samples: int = 0
    clip: str = ""
    message_types: tuple[str, ...] = ()  # optionally restrict both listing and download
    guard: str = ""  # item policy for a saved stretch, not the source of its coordinates


@dataclass(frozen=True, slots=True)
class View:
    """How to draw. None leaves the choice to the server."""

    low_hz: float | None = None
    high_hz: float | None = None
    size: int | None = None
    overlap: float | None = None
    window: str = "hann"
    average: int | None = None
    level_low: float = -150.0
    level_high: float = 0.0

    def __post_init__(self) -> None:
        if self.size is not None and self.size not in SIZES:
            sizes = f"{SIZES[0]} to {SIZES[-1]}"
            raise Problem("bad_size", f"The transform size is a power of two from {sizes}.")
        if self.overlap is not None and not 0 <= self.overlap <= MOST_OVERLAP:
            raise Problem("bad_overlap", f"The overlap is from 0 to {MOST_OVERLAP}.")
        if self.window not in WINDOWS:
            raise Problem("bad_window", f"The window is one of {', '.join(WINDOWS)}.")
        if self.average is not None and not 1 <= self.average <= MOST_AVERAGE:
            raise Problem("bad_average", f"The average is from 1 to {MOST_AVERAGE} transforms.")
        low, high = LEVELS
        if not (low <= self.level_low and self.level_high <= high) or (
            self.level_high - self.level_low < LEAST_RANGE
        ):
            message = f"The level range is within {low:g} to {high:g} dB and {LEAST_RANGE:g} dB or more wide."
            raise Problem("bad_levels", message)
        if None not in (self.low_hz, self.high_hz) and self.low_hz >= self.high_hz:  # ty: ignore[unsupported-operator]
            raise Problem("bad_frequencies", "The lower frequency must be below the upper one.")


# Which clips may be shown


@dataclass(frozen=True, slots=True)
class Cleared:
    """A clip of which every sample may be shown, after the whole-band policy check."""

    clip: Clip
    recording: UUID
    set_id: int
    source_rate: int
    source_centre: int
    source_start: datetime
    kept: tuple[hidden.Range, ...] | None  # samples of the recording that are not silence
    archive: Archive | None = None

    @property
    def id(self) -> str:
        """Its opaque public name, independent of the filename."""
        return self.clip.sha256[:32]

    @property
    def complete(self) -> bool:
        """Whether this clip is available without any parts stored as silence."""
        return self.kept is None and self.clip.state == "available"

    def second(self, sample: float) -> float:
        """The second of the recording at which a sample of the clip was heard."""
        return self.clip.first / self.source_rate + sample / self.clip.rate_hz

    def utc_at(self, sample: int) -> datetime:
        """Use the clip clock for absolute times, not the gap-free display offset."""
        if self.archive:
            return self.archive.utc_at(self.clip.first + sample)
        return self.clip.start + timedelta(seconds=sample / self.clip.rate_hz)

    def inside(self, first: int, stop: int) -> tuple[int, int]:
        """Samples of the recording as samples of the clip, as far as it reaches."""
        a = (first - self.clip.first) * self.clip.rate_hz // self.source_rate
        b = -((self.clip.first - stop) * self.clip.rate_hz // self.source_rate)
        return max(0, a), min(self.clip.stored, b)

    def flat(self) -> tuple[float, float]:
        half = min(self.clip.width_hz, self.clip.rate_hz) / 2
        return self.clip.centre_hz - half, self.clip.centre_hz + half

    def silent(self, first: int, stop: int) -> list[hidden.Range]:
        """The samples of the clip in a range of it that were stored as silence."""
        if self.kept is None:
            return []
        there = hidden.union(self.inside(a, b) for a, b in self.kept)
        return hidden._less((first, stop), there)

    def public(self) -> dict[str, Any]:
        clip = self.clip
        return {
            "clip": self.id,
            "recording": self.recording.hex,
            "first": clip.first,
            "samples": clip.samples,
            "start": stamp(clip.start),
            "seconds": clip.stored / clip.rate_hz,
            "centre_hz": clip.centre_hz,
            "usable_hz": clip.width_hz,
            "rate_hz": clip.rate_hz,
            "bytes": 4 * clip.stored,
            "partly_silent": self.kept is not None,
            "whole": clip.whole,
            "state": clip.state,
        }


@dataclass(frozen=True, slots=True)
class _Place:
    """What was asked for, once the search copy has been read."""

    asked: catalogue._Asked
    known: catalogue._Set | None
    clips: list[Cleared]
    why: list[dict[str, str]]
    all: bool = False  # the whole clip is wanted, not only the range in "asked"


async def _channels(conn: AsyncConnection, known: catalogue._Set, one: Cleared) -> list[int]:
    """The frequencies in a clip at which the answer of the catalogue can differ.

    It looks at what lies up to hidden.CARRIER away. So between two frequencies that are at that
    distance from something, the answer stays the same, and a look on both sides of each is enough.
    """
    half = one.clip.rate_hz // 2 + 1  # beyond the usable width there are samples too
    low, high = one.clip.centre_hz - half, one.clip.centre_hz + half
    found: set[int] = set()
    if one.archive is None:
        rows = await conn.execute(
            """SELECT DISTINCT freq_hz,detail,short FROM viewer_derived.clip_skip
            WHERE set_id=%s AND freq_hz BETWEEN %s AND %s""",
            (known.id, low - hidden.CARRIER, high + hidden.CARRIER),
        )
        found = {
            freq
            async for freq, detail, short in rows
            if catalogue.meaning(detail, short)[0] in ("encrypted", "excluded")
        }
    rows = await conn.execute(
        f"""SELECT DISTINCT e.freq_hz,{content.ENCRYPTED} FROM event e
        LEFT JOIN call c ON c.event_id=e.id
        WHERE e.recording_id=(SELECT id FROM recording WHERE uid=%(recording)s)
            AND e.freq_hz BETWEEN %(low)s AND %(high)s AND (e.kind='call' OR {content.MARKED})""",
        {"recording": one.recording, "low": low - hidden.REACH, "high": high + hidden.REACH},
    )
    heard = await rows.fetchall()
    found |= {freq for freq, secret in heard if secret}
    found |= {freq for freq, _ in heard if any(abs(freq - f) <= hidden.REACH for f in found)}
    if not found:
        return [one.clip.centre_hz]
    steps = (0, *(sign * (hidden.CARRIER + more) for sign in (1, -1) for more in (0, 1)))
    near = {freq + step for freq in found for step in steps}
    return sorted({one.clip.centre_hz, low, high} | {freq for freq in near if low < freq < high})


async def _cleared(
    conn: AsyncConnection, known: catalogue._Set, asked: catalogue._Asked, clip: Clip
) -> Cleared | str:
    """The clip, if the catalogue would give out its samples on every channel in it, or why not."""
    rows = await conn.execute(
        """SELECT s.rate_hz,s.centre_hz,s.start,c.kept FROM viewer_derived.clip c
        JOIN viewer_derived.clip_set s ON s.id=c.set_id WHERE c.set_id=%s AND c.key=%s""",
        (known.id, clip.key),
    )
    row = await rows.fetchone()
    assert row, "both statements read one snapshot"
    rate, centre, start, kept = row
    if kept is not None:
        kept = tuple((part.lower, part.upper) for part in kept)
    one = Cleared(clip, asked.recording, known.id, rate, centre, start, kept)
    return await _policy(conn, known, asked, one)


async def _policy(
    conn: AsyncConnection, known: catalogue._Set, asked: catalogue._Asked, one: Cleared
) -> Cleared | str:
    clip, kept = one.clip, one.kept
    stop = clip.first + clip.samples
    holds = kept if kept is not None else ((clip.first, stop),)
    whole = catalogue._Asked(
        asked.recording, clip.centre_hz, clip.first, stop, "observation", "unknown"
    )
    for freq in await _channels(conn, known, one):
        # The open control of a network that encrypts has a clip with silence in all other slots.
        # The catalogue gives it out for a control message, but not for a stretch. So on the
        # carrier of the message, which is wider than one channel, the question is about the message.
        own = asked.id is not None and kept is not None
        own = own and abs(freq - asked.freq_hz) <= 2 * hidden.CARRIER
        this = replace(asked if own else whole, freq_hz=freq)
        skips = [] if one.archive else await catalogue._skips(conn, known, this)
        if never := [skip.code for skip in skips if skip.rules_out(this)]:
            return never[0]
        ranges, secret = await catalogue._hidden(conn, known, this, skips)
        if secret or any(a < last and b > first for a, b in ranges for first, last in holds):
            return "encrypted"
    return one


async def _find(
    conn: AsyncConnection,
    where: Where,
    *,
    first_complete: bool = False,
    cutting: bool = False,
    root: Root | None = None,
    lane: files.Lane | None = None,
) -> _Place:
    """Check clips in preference order. Measure needs only the first usable match."""
    guard = None
    if where.item:
        asked, known, found = await catalogue._item(conn, where.item, where.recording)
        if where.message_types and (
            asked.kind != "message" or asked.protocol not in where.message_types
        ):
            why = {
                "code": "unsupported_type",
                "message": "This reader does not support this type of item.",
            }
            return _Place(asked, None, [], [why])
    else:
        assert where.first is not None
        uid = ids.recording(where.recording)
        stop = where.first + where.samples
        asked = catalogue._Asked(uid, where.freq_hz, where.first, stop, "observation", "unknown")
        denied = []
        if where.guard:
            # A fresh decode may no longer overlap the saved cut. Only absence of coverage
            # is harmless. Honour every policy refusal in the same snapshot as the range.
            guard, _, current = await catalogue._item(conn, where.guard, where.recording)
            denied = [code for code in current.why if code not in ("other", "sampled", "too_weak")]
        found = (
            catalogue.Found(why=denied)
            if denied
            else await catalogue.at(conn, uid, where.freq_hz, where.first, where.samples)
        )
        known = await catalogue._set(conn, uid)
    if isinstance(known, str):
        if (
            known == "waiting"
            and found.why == ["waiting"]
            and root
            and lane
            and (source := await _source(conn, root, asked.recording))
        ):
            return await _direct(
                conn, root, lane, source, asked, where, guard=guard, cutting=cutting
            )
        return _Place(asked, None, [], [_why(code) for code in found.why])
    clips, why = [], list(found.why)
    try:
        async with asyncio.timeout(_CLEAR_SECONDS):
            for clip in found.clips:
                one = await _cleared(conn, known, asked, clip)
                if isinstance(one, Cleared):
                    clips.append(one)
                    if first_complete and one.complete and (not where.clip or one.id == where.clip):
                        break
                elif one not in why:
                    why.append(one)
    except TimeoutError:
        message = "It could not be made sure in time that this may be shown."
        raise Problem("signal_unsure", message, 503, retry=True) from None
    whole = bool(where.item) and where.first is None
    if where.first is not None:  # a part of an item's clip
        asked = replace(asked, first=where.first, stop=where.first + where.samples)
    return _Place(asked, known, clips, [] if clips else [_why(code) for code in why], whole)


@dataclass(frozen=True, slots=True)
class _Source:
    name: str
    start: datetime
    rate: int
    centre: int
    seconds: float


async def _source(conn: AsyncConnection, root: Root, recording: UUID) -> _Source | None:
    """Only search paths under this root's original recordings directory opt into fallback."""
    rows = await conn.execute(
        "SELECT path,start,rate,centre_hz,seconds FROM recording WHERE uid=%s", (recording,)
    )
    if row := await rows.fetchone():
        path, start, rate, centre, seconds = row
        prefix = root.prefix.rstrip("/") + "/recordings/"
        if (
            rate
            and centre is not None
            and seconds
            and math.isfinite(seconds)
            and path.startswith(prefix)
        ):
            for extension in (".sigmf-data.zst", ".sigmf-data", ".sigmf-meta"):
                if path.endswith(extension):
                    return _Source(
                        path[len(prefix) : -len(extension)], start, rate, centre, seconds
                    )
    return None


async def _direct(
    conn: AsyncConnection,
    root: Root,
    lane: files.Lane,
    source: _Source,
    asked: catalogue._Asked,
    where: Where,
    *,
    guard: catalogue._Asked | None = None,
    cutting: bool = False,
    viewport: tuple[float, float] | None = None,
) -> _Place:
    """Offer short overlapping cuts of an original, with no set to supply additional skips."""
    known = catalogue._Set(0, source.rate, 0)
    if where.first is not None:
        asked_range = replace(asked, first=where.first, stop=where.first + where.samples)
    else:
        asked_range = asked
    all_ = bool(where.item) and where.first is None
    try:
        async with asyncio.timeout(_CLEAR_SECONDS):
            for check in (guard, asked if asked.id else None):
                if check:
                    ranges, secret = await catalogue._hidden(conn, known, check, [])
                    if secret or any(a < check.stop and b > check.first for a, b in ranges):
                        return _Place(asked_range, known, [], [_why("encrypted")])
            archive = await lane.run(lambda step: Archive.open(root.folder, source.name, step))
            if (archive.start, archive.rate, archive.centre) != (
                source.start,
                source.rate,
                source.centre,
            ) or not math.isclose(
                archive.samples / archive.rate,
                source.seconds,
                rel_tol=1e-7,
                abs_tol=1 / archive.rate,
            ):
                raise files._changed()
            first, stop = asked_range.first, min(archive.samples, asked_range.stop)
            low, high = archive.centre - archive.width / 2, archive.centre + archive.width / 2
            fits = (
                low < asked.freq_hz < high
                if viewport is None
                else low < viewport[1] and high > viewport[0]
            )
            if not fits or first >= stop:
                return _Place(asked_range, known, [], [_OUTSIDE])
            span = min(archive.rate, MAX_CUT)
            hop = span // 2
            at = first // hop * hop
            starts = range(max(0, at - hop), stop if viewport else at + hop, hop)
            if cutting and not where.clip:
                # A download may span several preview windows. Clear the whole band and
                # all filter context together, never stitch separately authorised replies.
                begin = max(0, min(at, first - _MixDown.MAX_PAD))
                starts = range(begin, begin + 1)
                span = max(at + span, stop + _MixDown.MAX_PAD) - begin
            clips, why = [], []
            for begin in starts[:_COVER_CLIPS]:
                end = min(begin + span, archive.samples)
                if end <= first or not archive.continuous(begin, end):
                    continue
                token = (asked.recording, archive.signature, archive.side_digest, begin, end)
                digest = hashlib.sha256(str(token).encode()).hexdigest()
                clip = Clip(
                    "",
                    0,
                    0,
                    digest,
                    begin,
                    end - begin,
                    archive.centre,
                    archive.width,
                    archive.rate,
                    end - begin,
                    archive.scale,
                    archive.utc_at(begin),
                    archive.signature[0],
                    digest,
                    archive.side_digest,
                    "available",
                    asked_range.stop <= end,
                )
                one = Cleared(
                    clip,
                    asked.recording,
                    0,
                    archive.rate,
                    archive.centre,
                    archive.start,
                    None,
                    archive,
                )
                result = await _policy(conn, known, asked, one)
                if isinstance(result, Cleared):
                    clips.append(result)
                elif result not in why:
                    why.append(result)
            clips.sort(key=lambda one: (not one.clip.whole, -one.clip.first))
            return _Place(
                asked_range,
                known,
                clips,
                [] if clips else ([_why(code) for code in why] or [_OUTSIDE]),
                all_,
            )
    except TimeoutError:
        message = "It could not be made sure in time that this may be shown."
        raise Problem("signal_unsure", message, 503, retry=True) from None
    except Problem as problem:
        if files._code(problem) not in _LOST | {"original_removed"}:
            raise
        return _Place(asked_range, known, [], [_said(problem)])


def _pick(place: _Place, where: Where) -> Cleared | None:
    """The clip that was named, or else the best one that is there."""
    if where.clip:
        for one in place.clips:
            if one.id == where.clip:
                return one
        if place.clips:
            message = "This clip is not the one for this place any more. Read the list again."
            raise Problem("clip_changed", message, 409)
        return None
    return next((one for one in place.clips if one.clip.state == "available"), None) or next(
        iter(place.clips), None
    )


# Reading


@dataclass(frozen=True, slots=True)
class _Tile:
    offset: int
    length: int
    rows: int
    digest: str


@dataclass(frozen=True, slots=True)
class _Index:
    """What spectrum/index.json says."""

    tile: int
    low: float
    step: float
    window: str
    gaps: tuple[tuple[float, int], ...]
    levels: tuple[dict[str, Any], ...]
    tiles: dict[tuple[int, str, int, int], _Tile]
    centre_hz: float
    rate_hz: int
    cells: np.ndarray | None = None  # the original NPZ has one unpacked mean level

    def shape(self, level: int, column: int) -> int:
        """How many columns a tile has."""
        return min(self.tile, self.levels[level]["bins"] - column * self.tile)

    def lowest(self, level: int) -> float:
        """The frequency in the middle of the first column. A wider column joins several fine ones."""
        fine, wide = self.levels[0]["bin_hz"], self.levels[level]["bin_hz"]
        return self.centre_hz - self.rate_hz / 2 + (wide - fine) / 2

    def finest(self, level: int, tall: int = 1, wide: int = 1) -> dict[str, float]:
        """The spacing and the real resolution of a level, or of so many of its rows and columns joined."""
        one = self.levels[level]
        each, seconds = one["bin_hz"] * wide, one["row_seconds"] * tall
        noise = _noise_bins(self.window) * self.levels[0]["bin_hz"]
        return {
            "bin_hz": each,
            "resolution_hz": max(each, noise),
            "row_seconds": seconds,
            "resolution_seconds": seconds,
        }


def _window(name: str, size: int) -> np.ndarray:
    turn = 2 * np.pi * np.arange(size) / size
    if name == "hann":
        found = 0.5 - 0.5 * np.cos(turn)
    elif name == "hamming":
        found = 0.54 - 0.46 * np.cos(turn)
    elif name == "blackman":
        found = 0.42 - 0.5 * np.cos(turn) + 0.08 * np.cos(2 * turn)
    else:
        found = np.ones(size)
    return found.astype(np.float32)


def _noise_bins(name: str) -> float:
    """How wide the window makes a line, in bins: its equivalent noise bandwidth."""
    window = _window(name, 1024).astype(np.float64)
    return float(len(window) * np.sum(window**2) / np.sum(window) ** 2)


def _json(data: bytearray) -> Any:
    try:
        return json.loads(data)
    except ValueError, RecursionError:
        raise _bad_format() from None


def _whole(value: Any, least: int = 0, most: int = _BASE) -> int:
    if type(value) is not int or not least <= value <= most:
        raise _bad_format()
    return value


def _real(value: Any, least: float = -math.inf) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value <= least:
        raise _bad_format()
    return float(value)


def _all(root: Path, parts: tuple[str, ...], digest: str, step: Step) -> bytearray:
    """A small file as a whole, if it is the one that the manifest listed."""
    data = bytearray()
    files._scan(root, parts, files.MOST_MANIFEST, step, data.extend)
    if hashlib.sha256(data).hexdigest() != digest:
        raise files._changed()
    return data


def _spectrum_folder(found: Spectrum) -> tuple[str, ...]:
    return found.plan, str(found.ordinal), str(found.attempt), "spectrum"


def _gap_samples(lost: Any, rate: int) -> int:
    """Some version 1 writers copied decimal seconds instead of integer sample counts."""
    if type(lost) is float:
        seconds = _real(lost, 0)
        if seconds > _BASE / rate:
            raise _bad_format()
        return _whole(round(seconds * rate), 1)
    return _whole(lost)


def _read_index(root: Path, found: Spectrum, step: Step) -> _Index:
    parts = (*_spectrum_folder(found), "index.json")
    index = _json(_all(root, parts, found.index_sha256, step))
    try:
        if index.get("tile_digests") is None:
            message = "The tiles of this spectrum have no digests, so they cannot be checked."
            raise Problem("spectrum_unchecked", message, 409)
        tile = _whole(index["tile"], 16, 1024)
        levels = tuple(
            {
                "bins": _whole(level["bins"], 1),
                "rows": _whole(level["rows"]),
                "bin_hz": _real(level["bin_hz"], 1e-9),
                "row_seconds": _real(level["row_seconds"], 1e-9),
                "planes": [str(plane) for plane in level["planes"]],
            }
            for level in index["levels"]
        )
        step_db = _real(index["db_step"], 0)
        if not levels or step_db > 10:
            raise _bad_format()
        tiles = {}
        for one, digest in zip(index["tiles"], index["tile_digests"], strict=True):
            step()
            level, plane, row, column, offset, length, rows, *_ = one
            _whole(level, 0, len(levels) - 1)
            _whole(column, 0, (levels[level]["bins"] - 1) // tile)
            tiles[level, str(plane), _whole(row), column] = _Tile(
                _whole(offset),
                _whole(length, 1, 2 * tile * tile + 1024),
                _whole(rows, 1, tile),
                digest,
            )
            if not re.fullmatch("[0-9a-f]{32}", digest):
                raise _bad_format()
        rate = _whole(index["rate_hz"], 1)
        gaps = tuple((_real(at), _gap_samples(lost, rate)) for at, lost in index.get("gaps") or ())
        window = index.get("window", "hann")
        if window not in WINDOWS:
            raise _bad_format()
        return _Index(
            tile,
            _real(index["db_low"]),
            step_db,
            window,
            gaps,
            levels,
            tiles,
            _real(index["centre_hz"]),
            rate,
        )
    except KeyError, TypeError, ValueError, AttributeError, IndexError:
        raise _bad_format() from None


def _part(file: int, offset: int, length: int, digest: str, step: Step) -> bytes:
    """A piece of a file, if it is still the one that was listed."""
    data = bytearray()
    while len(data) < length:
        step()
        part = os.pread(file, min(files.CHUNK, length - len(data)), offset + len(data))
        if not part:
            raise files._changed()
        data += part
    if hashlib.sha256(data).hexdigest()[: len(digest)] != digest:
        raise files._changed()
    return bytes(data)


class _Opened:
    """A regular file of the share, open for reading pieces of it."""

    def __init__(self, root: Path, parts: tuple[str, ...], step: Step) -> None:
        self.file = files._open(root, parts, step)
        if not stat.S_ISREG(os.fstat(self.file).st_mode):
            os.close(self.file)
            raise files._refused()

    def __enter__(self) -> int:
        return self.file

    def __exit__(self, *_: object) -> None:
        os.close(self.file)


def _read_tiles(
    root: Path,
    found: Spectrum,
    index: _Index,
    wanted: Iterable[tuple[int, str, int, int]],
    step: Step,
) -> Generator[np.ndarray]:
    """Single tiles, one at a time. Only their own bytes are read from a clip set."""
    if index.cells is not None:
        size = index.tile
        for level, plane, row, column in wanted:
            step()
            part = index.cells[row * size : (row + 1) * size, column * size : (column + 1) * size]
            if level != 0 or plane != "mean" or not part.size:
                raise Problem("no_tile", "There is no such tile in this spectrum.", 404)
            yield part
        return
    with _Opened(root, (*_spectrum_folder(found), "tiles.bin"), step) as file:
        for place in wanted:
            one = index.tiles.get(place)
            if not one:
                raise Problem("no_tile", "There is no such tile in this spectrum.", 404)
            body = _part(file, one.offset, one.length, one.digest, step)
            columns = index.shape(place[0], place[3])
            size = one.rows * columns
            reader = zlib.decompressobj()
            try:
                values = reader.decompress(body, size + 1)
            except zlib.error:
                raise _bad_format() from None
            if len(values) != size or not reader.eof:
                raise _bad_format()
            yield np.frombuffer(values, np.uint8).reshape(one.rows, columns)


@dataclass(frozen=True, slots=True)
class _Frame:
    """One zstd frame of a clip: about a second of it."""

    offset: int
    length: int
    first: int
    samples: int
    digest: str


def _data(clip: Clip) -> tuple[str, ...]:
    return *clip.folder, f"{clip.key}.sigmf-data.zst"


def _measure(root: Path, one: Cleared, step: Step) -> tuple[_Frame, ...]:
    """Read a whole clip once, compare it with its digest, and note where each second is."""
    clip = one.clip
    whole, held, found = hashlib.sha256(), bytearray(), []
    offset = first = 0

    def begin(size: int) -> None:
        if size != clip.bytes:
            raise files._changed()

    def take(part: bytes) -> None:
        nonlocal offset, first
        whole.update(part)
        held.extend(part)
        while held:
            try:
                size = zstd.get_frame_size(held)
                length = zstd.get_frame_info(held).decompressed_size
            except zstd.ZstdError:  # the rest of it is still to come, or it is no frame at all
                if len(held) > _MOST_FRAME:
                    raise _bad_format() from None
                return
            if not length or length % 4 or length > 4 * _MOST_SECOND:
                raise _bad_format()
            if len(found) == _MOST_FRAMES:
                raise _bad_format()
            frame = hashlib.sha256(memoryview(held)[:size]).hexdigest()
            found.append(_Frame(offset, size, first, length // 4, frame))
            offset += size
            first += length // 4
            del held[:size]

    files._scan(root, _data(clip), _MOST_CLIP, step, take, begin)
    if whole.hexdigest() != clip.sha256:
        raise files._changed()
    if held or first != clip.stored:
        raise _bad_format()
    return tuple(found)


def _seconds(
    root: Path, one: Cleared, frames: tuple[_Frame, ...], first: int, stop: int, step: Step
) -> Generator[bytes]:
    """The stored samples of a range, a second or less at a time."""
    if one.archive:
        yield from one.archive.blocks(one.clip.first + first, one.clip.first + stop, step)
        return
    with _Opened(root, _data(one.clip), step) as file:
        for frame in frames:
            if frame.first >= stop or frame.first + frame.samples <= first:
                continue
            body = _part(file, frame.offset, frame.length, frame.digest, step)
            step()
            try:
                values = zstd.decompress(body)
            except zstd.ZstdError:
                raise _bad_format() from None
            if len(values) != 4 * frame.samples:
                raise _bad_format()
            yield values[4 * max(0, first - frame.first) : 4 * (stop - frame.first)]


@dataclass(frozen=True, slots=True)
class _Raw:
    """A clip that is ready to be drawn from."""

    one: Cleared
    frames: tuple[_Frame, ...]
    full_scale: float | None  # in values of the original, if the sidecar says it

    def samples(self, root: Path, first: int, stop: int, step: Step) -> Iterator[np.ndarray]:
        """Samples as parts of full scale, or in values of the original where that is not known."""
        unit = np.float32(1 / (self.one.clip.scale * (self.full_scale or 1.0)))
        for values in _seconds(root, self.one, self.frames, first, stop, step):
            for at in range(0, len(values), 4 * _BATCH):
                part = np.frombuffer(values[at : at + 4 * _BATCH], "<i2").astype(np.float32)
                part *= unit
                yield part.view(np.complex64)

    def buffered(
        self, buffer: tuple[int, np.ndarray], first: int, stop: int
    ) -> Iterator[np.ndarray]:
        """Match the frame and batch boundaries of samples so FFT rounding stays identical."""
        base, samples = buffer
        assert base <= first and stop <= base + len(samples)
        if self.one.archive:
            yield samples[first - base : stop - base]
            return
        for frame in self.frames:
            left = max(frame.first, first)
            right = min(frame.first + frame.samples, stop)
            for at in range(left, right, _BATCH):
                yield samples[at - base : min(at + _BATCH, right) - base]

    @property
    def reference(self) -> str:
        return "full_scale" if self.full_scale else "original_value"


def _side(root: Path, one: Cleared, step: Step) -> dict[str, Any]:
    if one.archive:
        return one.archive.side()
    parts = (*one.clip.folder, f"{one.clip.key}.sigmf-meta")
    side = _json(_all(root, parts, one.clip.meta_sha256, step))
    if not isinstance(side, dict) or not isinstance(side.get("global"), dict):
        raise _bad_format()
    return side


def _full_scale(side: dict[str, Any]) -> float | None:
    value = side["global"].get("airsweeper:full_scale")
    return None if value is None else _real(value, 0)


# Drawing


def _values(cells: np.ndarray) -> str:
    return base64.b64encode(cells.tobytes()).decode()


def _draw(
    root: Path,
    raw: _Raw,
    view: View,
    first: int,
    stop: int,
    step: Step,
    *,
    buffer: tuple[int, np.ndarray] | None = None,
) -> dict[str, Any]:
    """A spectrum of a range of the clip, in samples of the clip."""
    one, clip = raw.one, raw.one.clip
    length = stop - first
    size = view.size or max(
        SIZES[0], min(_DEFAULT_SIZE_LIMIT, 1 << max(0, math.isqrt(max(1, length)).bit_length()))
    )
    if clip.stored < size:
        message = "The clip is shorter than one transform. Choose a smaller size."
        raise Problem("size_too_large", message)
    # A transform needs its full length, so a short range grows by its surroundings in the clip.
    if length < size:
        first = min(max(0, first - (size - length) // 2), clip.stored - size)
        length = size
    overlap = view.overlap
    if overlap is None:  # half, or none where that would be too much
        overlap = 0.5 if 2 * length <= _MOST_WORK else 0.0
    hop = max(1, round(size * (1 - overlap)))
    count = 1 + -((size - length) // hop)
    if first + size + (count - 1) * hop > clip.stored:  # so that the end of the clip is in it
        first = max(0, clip.stored - size - (count - 1) * hop)
        count = 1 + (clip.stored - first - size) // hop
    if count * size > _MOST_WORK:
        message = "That is too much for one picture. Choose less time or less overlap."
        raise Problem("too_much", message)

    spacing = clip.rate_hz / size
    flat = one.flat()
    low = max(flat[0], view.low_hz if view.low_hz is not None else -math.inf)
    high = min(flat[1], view.high_hz if view.high_hz is not None else math.inf)
    lowest = max(-(size // 2), math.ceil((low - clip.centre_hz) / spacing))
    highest = min(size // 2 - 1, math.floor((high - clip.centre_hz) / spacing))
    if highest < lowest:  # a band between two columns shows the nearer one
        lowest = highest = min(size // 2 - 1, round(((low + high) / 2 - clip.centre_hz) / spacing))
    columns = highest - lowest + 1
    limit = _MEASURE_ROWS if buffer is not None else _ROWS
    fewest = max(1, -(-count // max(1, min(limit, MOST_CELLS // columns))))
    average = view.average or min(MOST_AVERAGE, fewest)
    rows = -(-count // average)
    if rows * columns > MOST_CELLS:
        message = "That is too much for one picture. Choose a larger average, less time or a narrower band."
        raise Problem("too_much", message)

    end = first + size + (count - 1) * hop
    silent = _silences(one, first, end)
    window = _window(view.window, size)
    power = np.zeros((rows, columns), np.float32)
    chosen = np.arange(lowest, highest + 1) % size
    done, held = 0, np.empty(0, np.complex64)
    parts = (
        raw.samples(root, first, end, step) if buffer is None else raw.buffered(buffer, first, end)
    )
    for part in parts:
        held = np.concatenate([held, part])
        ready = 0 if held.size < size else 1 + (held.size - size) // hop
        for start in range(0, ready, max(1, _BATCH // size)):
            step()
            these = np.arange(start, min(ready, start + max(1, _BATCH // size)))
            pieces = sliding_window_view(held, size)[these * hop] * window
            found = fft.fft(pieces, axis=1, overwrite_x=True)[:, chosen]
            np.add.at(power, (done + these) // average, found.real**2 + found.imag**2)
        done += ready
        held = held[ready * hop :].copy()
    if done != count:
        raise _bad_format()
    each = np.full(rows, average, np.float32)
    each[-1] = count - (rows - 1) * average
    power /= each[:, None] * np.float32(np.sum(window, dtype=np.float64) ** 2)
    level = 10 * np.log10(power + np.float32(1e-30))
    unit = (view.level_high - view.level_low) / 255
    cells = np.clip(np.rint((level - view.level_low) / unit), 0, 255).astype(np.uint8)
    span = size + (min(average, count) - 1) * hop
    return {
        "source": "raw",
        "why": [],
        "clip": one.id,
        **_range(one, first, end),
        "rows": rows,
        "columns": columns,
        "low_hz": clip.centre_hz + lowest * spacing,
        "bin_hz": spacing,
        "resolution_hz": spacing * _noise_bins(view.window),
        "first_row_second": one.second(first + span / 2),
        "row_seconds": average * hop / clip.rate_hz,
        "resolution_seconds": span / clip.rate_hz,
        "reference": raw.reference,
        "level_low": view.level_low,
        "level_step": unit,
        "plane": "mean",
        "settings": {
            "size": size,
            "overlap": 1 - hop / size,
            "window": view.window,
            "average": average,
        },
        "silent": [_range(one, a, b) for a, b in silent],
        "values": _values(cells),
    }


def _silences(one: Cleared, first: int, stop: int) -> list[hidden.Range]:
    found = one.silent(first, stop)
    if len(found) > _MOST_SILENT:
        raise Problem("too_much", "Too many parts of this are silent. Choose less time.")
    return found


def _range(one: Cleared, first: int, stop: int) -> dict[str, Any]:
    """A range of a clip, in samples of the recording and as time."""
    rate = one.source_rate
    a = one.clip.first + first * rate // one.clip.rate_hz
    b = one.clip.first - (-stop * rate // one.clip.rate_hz)
    start = one.utc_at(first)
    seconds = (stop - first) / one.clip.rate_hz
    return {"first": a, "samples": b - a, "start": stamp(start), "seconds": seconds}


def _mix(samples: np.ndarray, first: int, offset: int, rate: int, step: Step) -> None:
    """Shift in place, reusing whole cycles where the float32 coefficients are identical."""
    if not offset:
        return
    shift = offset / rate
    period = rate // math.gcd(offset, rate)

    def oscillator(indices: np.ndarray) -> np.ndarray:
        cycles = indices * shift
        cycles -= np.floor(cycles)
        return np.exp(2j * np.pi * cycles)

    if period > min(_BATCH, samples.size // 2):
        for at in range(0, samples.size, _BATCH):
            step()
            part = samples[at : at + _BATCH]
            part *= oscillator(np.arange(first + at, first + at + part.size)).astype(np.complex64)
        return

    cycle = oscillator(np.arange(first, first + period))
    # The rounded shift and the two index products can differ from an integer
    # number of turns by up to two ulps at the largest index product. Allow
    # another factor of two beyond 2*pi for conversion to sine and cosine.
    error = 32 * math.ulp(max(1.0, abs(shift) * (first + samples.size)))
    parts = cycle.view(np.float64)
    varies = (parts - error).astype(np.float32) != (parts + error).astype(np.float32)
    uncertain = np.flatnonzero(varies.reshape(-1, 2).any(axis=1))
    table = cycle.astype(np.complex64)
    batch = (_BATCH // period) * period
    for at in range(0, samples.size, batch):
        step()
        part = samples[at : at + batch]
        rows = -(-part.size // period)
        factors = np.tile(table, rows)[: part.size]
        # Near a rounding boundary use the original absolute sample positions.
        indices = (np.arange(rows)[:, None] * period + uncertain).ravel()
        indices = indices[indices < part.size]
        factors[indices] = oscillator(first + at + indices)
        part *= factors


def _filter_channel(found: np.ndarray, rate: int, width: float) -> None:
    """Apply the symmetric cosine taper only where the passband rolls off."""
    spacing = 1 / (found.size * (1 / rate))
    # Keep the same bin centres and arithmetic as fftfreq, including odd lengths.
    first = max(1, int(0.4 * width / spacing))
    stop = min((found.size + 1) // 2, int(0.5 * width / spacing) + 1)
    away = np.arange(first, stop) * spacing
    slope = np.clip((away / (width / 2) - 0.8) / 0.2, 0, 1)
    weights = (0.5 + 0.5 * np.cos(np.pi * slope)).astype(np.float32)
    found[first:stop] *= weights
    found[-first:-stop:-1] *= weights
    found[stop : found.size - stop + 1] = 0


def _trace(
    root: Path, raw: _Raw, freq: int, width: float | None, points: int,
    first: int, stop: int, step: Step, *, picture: View | None = None,
) -> dict[str, Any]:  # fmt: skip
    """A full channel trace, or the frequency trace and waterfall used for measuring."""
    one, clip = raw.one, raw.one.clip
    low, high = one.flat()
    most = 2 * min(freq - low, high - freq)
    width = most if width is None else width
    if not clip.rate_hz / _MOST_TRACE < width <= most:
        message = f"The width must be above 0 and at most {max(0, most):g} Hz here."
        raise Problem("bad_width", message)
    if stop - first > _MOST_TRACE:
        raise Problem("too_much", "That is too much for one trace. Choose less time.")
    silent = _silences(one, first, stop)
    # The filter needs some samples on both sides.
    beside = min(math.ceil(8 * clip.rate_hz / width), _MOST_TRACE // 4)
    begin, end = max(0, first - beside), min(clip.stored, stop + beside)
    image = None
    if picture is None:
        held = np.concatenate(list(raw.samples(root, begin, end, step)))
    else:
        # A transform at either edge can reach beyond the filter padding. Draw before
        # mixing in place, then give the filter exactly the same range as /trace.
        base = min(begin, max(0, first - _DEFAULT_SIZE_LIMIT))
        limit = max(end, min(clip.stored, stop + _DEFAULT_SIZE_LIMIT))
        samples = np.concatenate(list(raw.samples(root, base, limit, step)))
        image = _draw(root, raw, picture, first, stop, step, buffer=(base, samples))
        held = samples[begin - base : end - base]
        del samples
    step()
    _mix(held, begin, clip.centre_hz - freq, clip.rate_hz, step)
    step()
    size = fft.next_fast_len(held.size + 2 * beside)
    found = fft.fft(held, size, overwrite_x=True)
    step()
    _filter_channel(found, clip.rate_hz, width)
    step()
    held = fft.ifft(found, overwrite_x=True)[first - begin : stop - begin]
    del found
    step()
    points = min(points, held.size)
    edges = np.linspace(0, held.size, points + 1).astype(np.int64)
    power = held.real**2 + held.imag**2
    there = None
    if silent:
        there = np.ones(held.size, bool)
        for a, b in silent:
            there[a - first : b - first] = False
        power *= there
    known = np.diff(edges) if there is None else np.add.reduceat(there, edges[:-1], dtype=np.int64)
    strength = np.add.reduceat(power, edges[:-1], dtype=np.float64)
    del power
    step()
    turns = np.empty(held.size, np.complex64)
    turns[0] = 0
    # An in-place product changes the last digit of some frequency points.
    turns[1:] = held[1:] * held[:-1].conj()
    if there is not None:
        turns[1:] *= there[1:] & there[:-1]
    turn = np.add.reduceat(turns, edges[:-1], dtype=np.complex128)
    del turns
    step()
    with np.errstate(divide="ignore", invalid="ignore"):
        level = 10 * np.log10(strength / known)
    seen = (known > 0) & np.isfinite(level)
    steady = seen & (np.abs(turn) > 0)
    listed = lambda values, good, digits: [
        round(float(value), digits) if fine else None
        for value, fine in zip(values, good, strict=True)
    ]
    each = held.size / points / clip.rate_hz
    trace = {
        "source": "raw",
        "why": [],
        "clip": one.id,
        **_range(one, first, stop),
        "centre_hz": freq,
        "width_hz": width,
        "points": points,
        "first_point_second": one.second(first) + each / 2,
        "point_seconds": each,
        "resolution_seconds": max(each, 1 / width),
        "resolution_hz": width,
        "reference": raw.reference,
        "frequency_hz": listed(freq + np.angle(turn) * clip.rate_hz / (2 * np.pi), steady, 3),
        "silent": [_range(one, a, b) for a, b in silent],
    }

    if image is not None:
        return {
            "image": {**image, "whole": True},
            "trace": {**trace, "whole": True},
            "retained": one.public(),
        }
    middle = (edges[:-1] + edges[1:]) // 2
    phase = np.unwrap(np.angle(held).astype(np.float64))[middle]
    return {
        **trace,
        "strength_db": listed(level, seen, 2),
        "phase_radians": listed(phase, seen if there is None else seen & there[middle], 4),
    }


def _joined(first: int, stop: int, total: int, most: int) -> tuple[int, int, int]:
    """A range that gives at most so many values once each is made of "factor" neighbours."""
    factor = -(-(stop - first) // most)
    size = factor * -(-(stop - first) // factor)
    stop = min(total, first + size)  # it grows, so that the last value has all its neighbours too
    return max(0, stop - size), stop, factor


def _join(
    root: Path, found: Spectrum, index: _Index, number: int,
    down: tuple[int, int, int], across: tuple[int, int, int], step: Step,
) -> np.ndarray:  # fmt: skip
    """The mean power of neighbours, added up tile by tile. Only the result is in memory as a whole."""
    (row, rows, tall), (column, columns, wide) = down, across
    size = index.tile
    r_tiles = range(row // size, (rows - 1) // size + 1)
    c_tiles = range(column // size, (columns - 1) // size + 1)
    # A tiled index may claim more than it holds. Direct arrays supply their own shape.
    if index.cells is None and len(r_tiles) * len(c_tiles) > len(index.tiles):
        raise _bad_format()
    power = 10 ** (index.step * np.arange(256) / 10)  # above the lowest level
    tops, sides = (np.arange(0, stop - first, factor) for first, stop, factor in (down, across))
    total = np.zeros((len(tops), len(sides)))
    wanted = ((number, "mean", r, c) for r in r_tiles for c in c_tiles)
    places = ((r * size, c * size) for r in r_tiles for c in c_tiles)
    end = time.monotonic() + _JOIN_SECONDS
    for (a, b), tile in zip(places, _read_tiles(root, found, index, wanted, step), strict=True):
        if time.monotonic() > end:
            message = "That is too much for one picture. Choose less time or a narrower band."
            raise Problem("too_much", message)
        part = tile[max(0, row - a) : rows - a, max(0, column - b) : columns - b]
        if part.shape[0] != min(rows, a + size) - max(row, a):
            raise _bad_format()
        y = (np.arange(part.shape[0]) + max(0, a - row)) // tall
        x = (np.arange(part.shape[1]) + max(0, b - column)) // wide
        starts = [np.flatnonzero(np.diff(at, prepend=-1)) for at in (y, x)]
        sums = np.add.reduceat(np.add.reduceat(power[part], starts[0], 0), starts[1], 1)
        total[y[0] : y[-1] + 1, x[0] : x[-1] + 1] += sums
    total /= np.minimum(tall, rows - row - tops)[:, None]
    total /= np.minimum(wide, columns - column - sides)
    return np.clip(np.rint(10 * np.log10(total) / index.step), 0, 255).astype(np.uint8)


def _stored_part(
    root: Path, found: Spectrum, index: _Index, asked: catalogue._Asked, view: View, rate: int,
    step: Step,
) -> dict[str, Any]:  # fmt: skip
    """The stored spectrum around a place, in the finest level that one picture can hold."""
    start, stop = asked.first / rate, asked.stop / rate
    fine = index.levels[0]
    bottom, top = index.centre_hz - index.rate_hz / 2, index.centre_hz + index.rate_hz / 2
    beside = max(12_500.0, 32 * fine["bin_hz"])
    low, high = view.low_hz, view.high_hz
    if low is None:
        low = asked.freq_hz - beside if high is None else high - 2 * beside
    if high is None:
        high = asked.freq_hz + beside if view.low_hz is None else low + 2 * beside
    low, high = max(bottom, low), min(top, high)
    if low >= high or start >= found.seconds or stop <= 0:
        message = "The recording does not reach this time or frequency."
        raise Problem("outside_recording", message, 404)
    for number, level in enumerate(index.levels):  # noqa: B007 - the last one is used if none fits
        row = min(level["rows"] - 1, max(0, math.floor(start / level["row_seconds"])))
        rows = min(level["rows"], max(row + 1, math.ceil(stop / level["row_seconds"])))
        column = max(0, math.floor((low - bottom) / level["bin_hz"]))
        columns = min(level["bins"], max(column + 1, math.ceil((high - bottom) / level["bin_hz"])))
        if rows - row <= _ROWS and (rows - row) * (columns - column) <= MOST_CELLS // 2:
            break
    if row < 0 or rows <= row or columns <= column:
        raise _bad_format()
    # Even the last level can be too large. Then rows and columns are joined.
    row, rows, tall = _joined(row, rows, level["rows"], _ROWS)
    height = -(-(rows - row) // tall)
    column, columns, wide = _joined(column, columns, level["bins"], MOST_CELLS // 2 // height)
    cells = _join(root, found, index, number, (row, rows, tall), (column, columns, wide), step)
    each = level["row_seconds"]
    first = round(row * each * rate)
    return {
        "source": "stored",
        "clip": None,
        "first": first,
        "samples": round(rows * each * rate) - first,
        "start": stamp(found.start + timedelta(seconds=row * each)),
        "seconds": (rows - row) * each,
        "rows": cells.shape[0],
        "columns": cells.shape[1],
        "low_hz": index.lowest(number) + (column + (wide - 1) / 2) * level["bin_hz"],
        "first_row_second": (row + tall / 2) * each,
        **index.finest(number, tall, wide),
        "joined": {"rows": tall, "columns": wide},
        "reference": "full_scale",
        "level_low": index.low,
        "level_step": index.step,
        "level": number,
        "plane": "mean",
        "settings": None,
        "silent": [],
        "values": _values(cells),
    }


# Downloads


# What a sidecar says about the clip and its recording, and may be passed on. It also holds the
# stored path of the recording, so a field that is not listed here is left out.
_TEXT = ("core:hw", "core:recorder", "core:author", "core:license", "airsweeper:radio")
_NUMBERS = ("airsweeper:gain", "airsweeper:full_scale", "airsweeper:requantised")
_NOTE_TEXT = ("core:label", "airsweeper:kind", "airsweeper:event_key")


def _is_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _is_text(value: Any) -> bool:
    return isinstance(value, str) and len(value) <= 200 and not re.search(r"[/\\]", value)


def _annotations(side: dict[str, Any], stored: int) -> list[dict[str, Any]]:
    """What the decoders read, as it was when the clip was made."""
    out = []
    for note in side.get("annotations") or ():
        if not isinstance(note, dict):
            raise _bad_format()
        first = _whole(note.get("core:sample_start"), 0, stored)
        one: dict[str, Any] = {"core:sample_start": first}
        if "core:sample_count" in note:
            one["core:sample_count"] = _whole(note["core:sample_count"], 0, stored - first)
        edges = {name: note.get(name) for name in ("core:freq_lower_edge", "core:freq_upper_edge")}
        if all(map(_is_number, edges.values())):
            one |= edges
        one |= {name: note[name] for name in _NOTE_TEXT if _is_text(note.get(name))}
        if _is_number(note.get("airsweeper:snr_db")):
            one["airsweeper:snr_db"] = note["airsweeper:snr_db"]
        out.append(one)
    return sorted(out, key=lambda one: one["core:sample_start"])


def _sigmf(
    one: Cleared, side: dict[str, Any], sha512: str, notes: list[dict[str, Any]]
) -> dict[str, Any]:
    clip, given = one.clip, side["global"]
    if given.get("core:datatype") != "ci16_le" or given.get("core:sample_rate") != clip.rate_hz:
        raise _bad_format()
    kept = []
    if one.kept is not None:
        silent = one.silent(0, clip.stored)
        kept = [[a, b - a] for a, b in hidden._less((0, clip.stored), silent)]
    original = {
        **{name: given[name] for name in _TEXT if _is_text(given.get(name))},
        **{name: given[name] for name in _NUMBERS if _is_number(given.get(name))},
        "airsweeper:usable_hz": clip.width_hz,
        "airsweeper:scale": clip.scale,
        "airsweeper:recording": one.recording.hex,
        "airsweeper:source_rate": one.source_rate,
        "airsweeper:source_centre_hz": one.source_centre,
        "airsweeper:source_start": stamp(one.source_start),
        "airsweeper:source_first": clip.first,
        "airsweeper:source_samples": clip.samples,
        **({} if one.kept is None else {"airsweeper:kept_samples": kept}),
    }
    return {
        "global": {
            "core:datatype": "ci16_le",
            "core:sample_rate": clip.rate_hz,
            "core:version": "1.2.0",
            "core:num_channels": 1,
            "core:sha512": sha512,
            "core:description": "Raw clip. Original value = stored value / airsweeper:scale. "
            "What the owner wrote is only in airsweeper:owner_notes.",
            "core:extensions": [{"name": "airsweeper", "version": "1.0.0", "optional": True}],
            **original,
            "airsweeper:owner_notes": notes,
        },
        "captures": [
            {
                "core:sample_start": 0,
                "core:frequency": clip.centre_hz,
                "core:datetime": stamp(clip.start),
            }
        ],
        "annotations": _annotations(side, clip.stored),
    }


async def _notes(conn: AsyncConnection, one: Cleared) -> list[dict[str, Any]]:
    """What the owner wrote about items in a clip. Nothing of it is mixed with what was decoded."""
    if not await refresh.existing(conn, "viewer.note"):
        return []
    low, high = one.flat()
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(
            """SELECT i.key,i.freq_hz,e.seconds::float8 AS seconds,
                coalesce(i.sample,round(extract(epoch FROM i.t-%(start)s)*%(rate)s))::bigint AS first,
                n.text AS note,f.key IS NOT NULL AS favourite,
                (SELECT array_agg(DISTINCT t.name ORDER BY t.name) FROM viewer.item_tag t
                    WHERE t.key=i.key AND t.recording=i.recording) AS tags,
                (SELECT jsonb_object_agg(c.field,c.value) FROM viewer.correction c
                    WHERE c.key=i.key AND c.recording=i.recording) AS corrections
            FROM viewer.item i
            LEFT JOIN recording r ON r.uid=i.recording
            LEFT JOIN event e ON e.recording_id=r.id AND e.uid=left(i.key,32)::uuid AND e.event_key=i.key
            LEFT JOIN viewer.note n ON n.key=i.key AND n.recording=i.recording
            LEFT JOIN viewer.favourite f ON f.key=i.key AND f.recording=i.recording
            WHERE i.recording=%(recording)s AND i.freq_hz BETWEEN %(low)s AND %(high)s
            ORDER BY first,i.key""",
            {
                "recording": one.recording,
                "low": math.ceil(low),
                "high": math.floor(high),
                "start": one.source_start,
                "rate": one.source_rate,
            },
        )
        rows = await cursor.fetchall()
    out = []
    for row in rows:
        stop = row["first"] + max(1, round((row["seconds"] or 0) * one.source_rate))
        first, last = one.inside(row["first"], stop)
        said = {
            name: row[name] for name in ("note", "favourite", "tags", "corrections") if row[name]
        }
        if said and first < last:
            about = {"event_key": row["key"], "frequency_hz": row["freq_hz"]}
            # Without a known length there is only a start.
            count = {"sample_count": last - first} if row["seconds"] else {}
            out.append({**about, "sample_start": first, **count, **said})
    return out


@dataclass(frozen=True, slots=True)
class Download:
    name: str
    size: int
    body: AsyncGenerator[bytes]
    space: Space


@dataclass(frozen=True, slots=True)
class Tile:
    data: bytes
    about: dict[str, Any]


@asynccontextmanager
async def _one_of(places: asyncio.Semaphore) -> AsyncGenerator[None]:
    """Only a few requests may compute at a time. The others wait a little."""
    try:
        async with asyncio.timeout(_TURN_SECONDS):
            await places.acquire()
    except TimeoutError:
        raise _busy() from None
    try:
        yield
    finally:
        places.release()


class Signals:
    """Everything of this module that a route may call. One of these serves the whole viewer."""

    def __init__(self, settings: Settings, db: Database) -> None:
        self._db = db
        self._root = settings.roots.get("clips")
        # Three sets of threads, so that a tile does not wait for a drawing or a slow download.
        self._quick, self._heavy, self._sent = (
            files.Lane(),
            files.Lane(_PATIENCE),
            files.Lane(_PATIENCE),
        )
        self._turns = asyncio.Semaphore(_DRAWN_AT_ONCE)
        self._readers = asyncio.Semaphore(_READ_AT_ONCE)
        self._indexes: OrderedDict[str, _Index] = OrderedDict()
        self._frames: OrderedDict[str, tuple[_Frame, ...]] = OrderedDict()
        self._digests: OrderedDict[str, tuple[files._Version, str]] = OrderedDict()

    @property
    def _folder(self) -> Path:
        if not self._root:
            message = "No folder for clips and spectrums is set up on this viewer."
            raise Problem("no_folder", message, 404)
        return self._root.folder

    # The stored spectrum

    async def _picture_in(
        self, conn: AsyncConnection, recording: UUID
    ) -> Spectrum | _Source | Problem:
        if found := await catalogue.spectrum(conn, recording):
            return found
        known = await catalogue._set(conn, recording)
        if (
            self._root
            and known == "waiting"
            and (source := await _source(conn, self._root, recording))
        ):
            return source
        code = known if isinstance(known, str) else "unreadable"
        return Problem(code, WHY[code], 404)

    async def _picture(self, recording: UUID, lane: files.Lane) -> tuple[Spectrum, _Index]:
        async with self._db.read() as conn:
            stored = await self._picture_in(conn, recording)
        return await self._read_picture(stored, lane)

    async def _read_picture(
        self, stored: Spectrum | _Source | Problem, lane: files.Lane
    ) -> tuple[Spectrum, _Index]:
        if isinstance(stored, Problem):
            raise stored
        if isinstance(stored, _Source):
            source = stored
            index = await self._survey_index(self._folder, source, lane)
            [level] = index.levels
            half = source.rate / 2
            seconds = level["rows"] * level["row_seconds"]
            if abs(seconds - source.seconds) > level["row_seconds"] + 1 / source.rate:
                raise files._changed()
            return Spectrum(
                "",
                0,
                0,
                source.start,
                seconds,
                round(source.centre - half),
                round(source.centre + half),
                list(index.levels),
                level["bin_hz"],
                level["row_seconds"],
                0,
                "",
                "",
                "available",
            ), index
        _state(stored.state)
        return stored, await self._index(lane, stored)

    async def _survey_index(self, root: Path, source: _Source, lane: files.Lane) -> _Index:
        signature = await lane.run(lambda step: Waterfall.signature(root, source.name, step))
        key = f"survey:{signature}"
        async with _one_of(self._readers):
            if key not in self._indexes:

                def read(step: Step) -> _Index:
                    water = Waterfall.open(root, source.name, step)
                    if Waterfall.signature(root, source.name, step) != signature:
                        raise files._changed()
                    return _Index(
                        TILE,
                        DB_LOW,
                        DB_STEP,
                        "hann",
                        (),
                        (water.level(),),
                        {},
                        water.centre,
                        water.rate,
                        water.cells,
                    )

                self._keep_index(key, await lane.run(read))
            index = self._indexes[key]
            if (index.rate_hz, index.centre_hz) != (source.rate, source.centre):
                raise files._changed()
            self._indexes.move_to_end(key)
            return index

    async def _index(self, lane: files.Lane, found: Spectrum) -> _Index:
        if found.index_sha256 not in self._indexes:
            root = self._folder
            async with _one_of(self._readers):
                if found.index_sha256 not in self._indexes:  # another request may have read it
                    index = await lane.run(lambda step: _read_index(root, found, step))
                    self._keep_index(found.index_sha256, index)
        self._indexes.move_to_end(found.index_sha256)
        return self._indexes[found.index_sha256]

    def _keep_index(self, digest: str, index: _Index) -> None:
        _keep(
            self._indexes,
            digest,
            index,
            _KEPT_INDEXES,
            lambda one: len(one.tiles) if one.cells is None else max(1, one.cells.size // 64),
        )

    async def spectrum(self, recording: UUID) -> dict[str, Any]:
        """What the stored spectrum of a recording has: its levels, scale and tiles."""
        found, index = await self._picture(recording, self._quick)
        return {
            "source": "stored",
            "recording": recording.hex,
            "start": stamp(found.start),
            "seconds": found.seconds,
            "centre_hz": index.centre_hz,
            "rate_hz": index.rate_hz,
            "tile": index.tile,
            "reference": "full_scale",
            "level_low": index.low,
            "level_step": index.step,
            "window": index.window,
            "gaps": [{"second": at, "samples": lost} for at, lost in index.gaps],
            "levels": [
                {
                    **{name: level[name] for name in ("bins", "rows", "planes")},
                    "low_hz": index.lowest(number),
                    **index.finest(number),
                }
                for number, level in enumerate(index.levels)
            ],
        }

    async def tile(self, recording: UUID, level: int, plane: str, row: int, column: int) -> Tile:
        """One tile, one byte for each value, row by row."""
        found, index = await self._picture(recording, self._quick)
        root = self._folder
        place = level, plane, row, column
        [cells] = await self._quick.run(
            lambda step: list(_read_tiles(root, found, index, [place], step))
        )
        rows, columns = cells.shape
        fine = index.finest(level)
        first = row * index.tile
        about = {
            "source": "stored",
            "rows": rows,
            "columns": columns,
            "low_hz": index.lowest(level) + column * index.tile * fine["bin_hz"],
            "first_row_second": (first + 0.5) * fine["row_seconds"],
            **fine,
            "reference": "full_scale",
            "level_low": index.low,
            "level_step": index.step,
        }
        return Tile(cells.tobytes(), about)

    # Raw clips

    async def clips(self, where: Where) -> dict[str, Any]:
        """Every clip that holds an item or a stretch and may be shown, the best first."""
        async with _one_of(self._turns), self._db.read() as conn:
            place = await _find(conn, where, root=self._root, lane=self._heavy)
        return {"clips": [one.public() for one in place.clips], "why": place.why}

    async def coverage(
        self, recording: UUID, first: int, stop: int, low: float, high: float
    ) -> dict[str, Any]:
        """A bounded set of visible, unsilenced clip outlines, cleared by the sample policy."""
        if self._root is None:
            return {"clips": [], "why": [], "complete": True}
        clips: list[dict[str, Any]] = []
        complete = False
        try:
            async with (
                asyncio.timeout(_COVER_SECONDS),
                _one_of(self._turns),
                self._db.read() as conn,
            ):
                if not await refresh.existing(conn, "viewer_derived.clip_set"):
                    return {"clips": [], "why": [], "complete": True}
                known = await catalogue._set(conn, recording)
                if isinstance(known, str):
                    if known == "waiting" and (
                        source := await _source(conn, self._root, recording)
                    ):
                        asked = catalogue._Asked(
                            recording, source.centre, first, stop, "observation", "unknown"
                        )
                        place = await _direct(
                            conn,
                            self._root,
                            self._heavy,
                            source,
                            asked,
                            Where(recording.hex),
                            viewport=(low, high),
                        )
                        return {
                            "clips": [one.public() for one in place.clips],
                            "why": place.why,
                            "complete": False,
                        }
                    return {"clips": [], "why": [_why(known)], "complete": True}
                async with conn.cursor(row_factory=dict_row) as cursor:
                    await cursor.execute(
                        """SELECT s.plan,s.ordinal,s.attempt,c.key,c.first,c.samples,c.centre_hz,
                        c.width_hz,c.rate_hz,c.stored,c.scale,c.start,c.bytes,c.sha256,c.meta_sha256,
                        c.state,false AS whole
                        FROM viewer_derived.clip c JOIN viewer_derived.clip_set s ON s.id=c.set_id
                        WHERE c.set_id=%(set)s AND s.state='available' AND c.state='available'
                            AND c.kept IS NULL AND c.first BETWEEN %(earliest)s AND %(stop)s
                            AND c.first<%(stop)s AND c.first+c.samples>%(first)s
                            AND c.centre_hz+least(c.width_hz::float8,c.rate_hz)/2>%(low)s
                            AND c.centre_hz-least(c.width_hz::float8,c.rate_hz)/2<%(high)s
                        ORDER BY c.first,c.centre_hz,c.key LIMIT %(limit)s""",
                        {
                            "set": known.id,
                            "earliest": first - known.longest,
                            "first": first,
                            "stop": stop,
                            "low": low,
                            "high": high,
                            "limit": _COVER_CLIPS + 1,
                        },
                    )
                    offered = await cursor.fetchall()
                for row in offered[:_COVER_CLIPS]:
                    clip = Clip(**row)
                    asked = catalogue._Asked(
                        recording,
                        clip.centre_hz,
                        clip.first,
                        clip.first + clip.samples,
                        "observation",
                        "unknown",
                    )
                    if isinstance(one := await _cleared(conn, known, asked, clip), Cleared):
                        clips.append(one.public())
                complete = len(offered) <= _COVER_CLIPS
        except TimeoutError:
            pass  # never mark an unchecked clip; the next smaller viewport can check it
        return {"clips": clips, "why": [], "complete": complete}

    async def _raw(self, one: Cleared, step_lane: files.Lane) -> _Raw:
        """Get a clip ready. The first time, all of it is read and compared with its digest."""
        _state(one.clip.state)
        root, digest = self._folder, one.clip.sha256
        if one.archive:
            return _Raw(one, (), one.archive.full_scale)
        side = await step_lane.run(lambda step: _side(root, one, step))
        frames = self._frames.get(digest)
        if frames is None:
            frames = await step_lane.run(lambda step: _measure(root, one, step))
            _keep(self._frames, digest, frames, _KEPT_CLIPS, len)
        self._frames.move_to_end(digest)
        return _Raw(one, frames, _full_scale(side))

    async def _show(
        self,
        where: Where,
        view: View,
        draw: Callable[[_Raw, int, int, int, Step], dict[str, Any]],
    ) -> bytes:
        """Run draw(clip, channel, first, stop, step), or give the stored spectrum of the place and why."""
        root = self._folder
        async with _one_of(self._turns):
            async with self._db.read() as conn:
                place = await _find(conn, where, root=self._root, lane=self._heavy)
                why, one, asked = place.why, _pick(place, where), place.asked
                # Select the fallback in the same snapshot, but read its files only if needed.
                stored = await self._picture_in(conn, asked.recording)
            if one:
                first, stop = one.inside(asked.first, asked.stop)
                if place.all:
                    first, stop = 0, one.clip.stored
                low, high = one.flat()
                misses = (view.low_hz is not None and view.low_hz >= high) or (
                    view.high_hz is not None and view.high_hz <= low
                )
                if first >= stop or misses:
                    why = [_OUTSIDE]
                else:
                    try:
                        raw = await self._raw(one, self._heavy)
                        whole = place.all or (
                            asked.first >= one.clip.first
                            and asked.stop <= one.clip.first + one.clip.samples
                        )
                        for edge in (view.low_hz, view.high_hz):
                            whole = whole and (edge is None or low <= edge <= high)
                        text = await self._heavy.run(
                            lambda step: _text(
                                {**draw(raw, asked.freq_hz, first, stop, step), "whole": whole}
                            )
                        )
                        return text
                    except Problem as problem:
                        if files._code(problem) not in _LOST:
                            raise
                        why = [_said(problem)]
            assert why
            known = place.known
            try:
                if known is None and isinstance(stored, Spectrum):
                    return _text({"source": None, "why": why})
                found, index = await self._read_picture(stored, self._heavy)
                rate = index.rate_hz if known is None else known.rate_hz
                text = await self._heavy.run(
                    lambda step: _text(
                        {
                            "why": why,
                            "whole": True,
                            **_stored_part(root, found, index, asked, view, rate, step),
                        }
                    )
                )
            except Problem as problem:
                if problem.body["error"]["retry"] or files._code(problem) == "too_much":
                    raise
                said = _said(problem)
                text = _text({"source": None, "why": why if said in why else [*why, said]})
            return text

    async def redraw(self, where: Where, view: View) -> bytes:
        """A spectrum from raw samples. Without a clip, the stored one and the reason."""
        root = self._folder
        return await self._show(
            where, view, lambda raw, _, first, stop, step: _draw(root, raw, view, first, stop, step)
        )

    async def measure(self, where: Where, view: View) -> bytes:
        """Select one uninterrupted clip and draw both plots under the same policy check."""
        async with _one_of(self._turns):
            async with self._db.read() as conn:
                place = await _find(
                    conn, where, first_complete=True, root=self._root, lane=self._heavy
                )
            complete = [c for c in place.clips if c.complete]
            one = _pick(replace(place, clips=complete), where)
            if one is None:
                why = place.why or [
                    {"code": "incomplete", "message": "No matching complete raw clip is available."}
                ]
                return _text({"why": why})
            clip, asked = one.clip, place.asked
            first, stop = (0, clip.stored) if place.all else one.inside(asked.first, asked.stop)
            half = math.floor(min(clip.width_hz, clip.rate_hz) / 2)
            low, high = clip.centre_hz - half, clip.centre_hz + half
            left = low if view.low_hz is None else view.low_hz
            right = high if view.high_hz is None else view.high_hz
            outside = not place.all and (
                asked.first < clip.first or asked.stop > clip.first + clip.samples
            )
            if outside or first >= stop or not low <= left < right <= high:
                return _text({"why": [_OUTSIDE]})
            view = replace(view, low_hz=left, high_hz=right)
            try:
                raw = await self._raw(one, self._heavy)

                def draw(step: Step) -> bytes:
                    result = _trace(
                        self._folder,
                        raw,
                        asked.freq_hz,
                        None,
                        MOST_POINTS,
                        first,
                        stop,
                        step,
                        picture=view,
                    )
                    return _text(result)

                return await self._heavy.run(draw)
            except Problem as problem:
                if files._code(problem) not in _LOST | {"too_much", "bad_width", "size_too_large"}:
                    raise
                # Keep the range controls available when a shorter span could work.
                return _text({"retained": one.public(), "why": [_said(problem)]})

    async def trace(self, where: Where, width: float | None, points: int) -> bytes:
        """Strength, frequency and phase over time. Without a clip, the stored spectrum."""
        if not 1 <= points <= MOST_POINTS:
            raise Problem("bad_points", f"A trace has from 1 to {MOST_POINTS} points.")
        root = self._folder
        return await self._show(
            where,
            View(),
            lambda raw, freq, first, stop, step: _trace(
                root, raw, freq, width, points, first, stop, step
            ),
        )

    async def cut(self, where: Where, low: int, high: int) -> bytes:
        """Check the entire source clip before preparing a channel download."""
        try:
            # A very narrow channel can still take hours of input to filter.
            async with _one_of(self._turns), asyncio.timeout(25):
                async with self._db.read() as conn:
                    place = await _find(
                        conn, where, root=self._root, lane=self._heavy, cutting=True
                    )
                one = _pick(place, where)
                if not one:
                    [first, *_] = place.why
                    status = 403 if first["code"] in ("encrypted", "excluded") else 404
                    raise Problem(first["code"], first["message"], status)
                for candidate in [one] if where.clip else place.clips:
                    left, right = candidate.flat()
                    if candidate.complete and candidate.clip.whole and left <= low < high <= right:
                        raw = await self._raw(candidate, self._heavy)
                        break
                else:
                    raise Problem(
                        "bad_range",
                        "Choose a time and channel inside one complete raw recording or clip.",
                    )
                return await self._heavy.run(
                    lambda step: _cut(self._folder, raw, where, low, high, step)
                )
        except TimeoutError:
            raise Problem("too_much", "This cut took too long. Choose less time.") from None

    async def _download(
        self, where: Where, notes: bool = False
    ) -> tuple[Cleared, list[dict[str, Any]]]:
        async with self._db.read() as conn:
            place = await _find(conn, where, root=self._root, lane=self._heavy)
            one = _pick(place, where)
            said = await _notes(conn, one) if one and notes else []
        if not one:
            [first, *_] = place.why
            status = 403 if first["code"] in ("encrypted", "excluded") else 404
            raise Problem(first["code"], first["message"], status)
        _state(one.clip.state)
        return one, said

    async def _version(self, one: Cleared) -> files._Version:
        def check(step: Step) -> files._Version:
            archive = one.archive
            parts = archive.parts(archive.name) if archive else _data(one.clip)
            with _Opened(self._folder, parts, step) as file:
                info = os.fstat(file)
                if info.st_size != one.clip.bytes:
                    raise files._changed()
                return files._version(info)

        return await self._quick.run(check)

    async def describe(self, where: Where) -> Cleared:
        """Check policy and file availability without reading the samples or reserving space."""
        one, _ = await self._download(where)
        await self._version(one)
        return one

    @asynccontextmanager
    async def reader_cut(self, where: Where) -> AsyncGenerator[tuple[bytes, int, int]]:
        """Hold a compute slot through the isolated read. Never extend a requested range."""
        async with _one_of(self._turns):
            one, _ = await self._download(where)
            clip = one.clip
            if not one.complete or not where.clip or where.first is None:
                raise Problem("clip_refused", "Choose an uninterrupted retained clip.", 403)
            end = where.first + where.samples
            low, high = one.flat()
            if not (
                clip.first <= where.first < end <= clip.first + clip.samples
                and low <= where.freq_hz < high
            ):
                raise Problem("bad_range", "That range is outside the clip.")
            first, stop = one.inside(where.first, end)
            rate = clip.rate_hz
            if not 16_000 <= rate <= 256_000 or not 64 <= stop - first <= min(8 * rate, 524288):
                raise Problem(
                    "unsupported_clip",
                    "Choose 64 to 524288 samples at 16 to 256 kHz, up to 8 seconds.",
                )
            raw = await self._raw(one, self._heavy)
            cut = await self._heavy.run(
                lambda step: b"".join(_seconds(self._folder, one, raw.frames, first, stop, step))
            )
            yield cut, rate, where.freq_hz - clip.centre_hz

    async def data(self, where: Where) -> Download:
        """The whole SigMF file for a local reader."""
        one = await self.describe(where)
        return await self.stream(one, 0, 4 * one.clip.stored)

    async def stream(self, one: Cleared, start: int, end: int) -> Download:
        """Send the selected bytes, checking each compressed frame before using it."""
        root = self._folder
        async with _one_of(self._turns):
            raw = await self._raw(one, self._heavy)
        if one.archive:
            # A cut can straddle two archive seconds. Ask for only the intersecting samples.
            rate, origin = one.archive.rate, one.clip.first
            left, right = start // 4, (end + 3) // 4
            boundary = rate - (origin + left) % rate + left
            spans: list[tuple[int, int, tuple[_Frame, ...]]] = [(left, min(boundary, right), ())]
            if boundary < right:
                spans.append((boundary, right, ()))
            space = held(8 * one.clip.stored)
        else:
            spans = [
                (f.first, f.first + f.samples, (f,))
                for f in raw.frames
                if 4 * f.first < end and 4 * (f.first + f.samples) > start
            ]
            space = held(8 * max(b - a for a, b, _ in spans))

        def second(span: tuple[int, int, tuple[_Frame, ...]]) -> Callable[[Step], bytes]:
            def read(step: Step) -> bytes:
                begin, stop, frames = span
                (part,) = _seconds(root, one, frames, begin, stop, step)
                return part[max(0, start - 4 * begin) : end - 4 * begin]

            return read

        # Notice missing or damaged data before starting the reply.
        try:
            first = await self._sent.run(second(spans[0]))
        except BaseException:
            space.free()
            raise

        async def body(part: bytes) -> AsyncGenerator[bytes]:
            try:
                for index, span in enumerate(spans):
                    if index:
                        part = await self._sent.run(second(span))
                    if one.archive:
                        for offset in range(0, len(part), files.CHUNK):
                            yield part[offset : offset + files.CHUNK]
                    else:
                        yield part
                    del part
            finally:
                space.free()

        return Download(f"airsweeper-{one.id}.sigmf-data", end - start, body(first), space)

    async def meta(
        self, where: Where, *, annotation: Callable[[Cleared], dict[str, Any]] | None = None
    ) -> tuple[str, bytes]:
        """The metadata that goes with the samples, with the owner's notes in a field of their own."""
        root = self._folder
        one, notes = await self._download(where, notes=True)
        version = await self._version(one)
        key = one.clip.sha256
        cached = self._digests.get(key)
        if cached and cached[0] == version:
            self._digests.move_to_end(key)
            checksum = cached[1]
        else:
            async with _one_of(self._turns):
                raw = await self._raw(one, self._heavy)

                def compute(step: Step) -> str:
                    digest = hashlib.sha512()
                    for part in _seconds(root, one, raw.frames, 0, one.clip.stored, step):
                        digest.update(part)
                    return digest.hexdigest()

                checksum = await self._heavy.run(compute)
                if await self._version(one) != version:
                    raise files._changed()
                _keep(self._digests, key, (version, checksum), _KEPT_CLIPS, len)

        # Only the sample checksum is stable. Check the sidecar and add current notes every time.
        def work(step: Step) -> bytes:
            side = _side(root, one, step)
            meta = _sigmf(one, side, checksum, notes)
            if annotation:
                meta["global"]["core:description"] = (
                    "Raw clip. Original value = stored value / airsweeper:scale. "
                    "Includes the owner's bookmark as an annotation."
                )
                meta["annotations"].append(annotation(one))
                meta["annotations"].sort(key=lambda item: item["core:sample_start"])
            return _text(meta)

        return f"airsweeper-{one.id}.sigmf-meta", await self._heavy.run(work)


def _survey_notes(archive: Archive, made: Meta, first: int) -> list[dict[str, Any]]:
    """Use the survey's own observations only when the original and visit agree."""
    path = Folder(archive.root).catalogue
    if not path.is_file() or path.is_symlink():
        return []
    try:
        with closing(Catalogue(path, readonly=True)) as source:
            source.db.execute("PRAGMA busy_timeout=1000")
            source.db.execute("BEGIN")
            visit = source.rows(
                "SELECT rate_hz,centre_hz,seconds,start_utc(start) FROM recording WHERE name=?",
                (archive.name,),
            )
            if not visit or tuple(visit[0]) != (
                archive.rate,
                archive.centre,
                archive.samples / archive.rate,
                start_utc(archive.start.isoformat()),
            ):
                return []
            # The catalogue exporter materialises the observations and their spans.
            # Bound both before asking it to do so, within the same read transaction.
            half = made.usable_hz // 2
            [(rows, lengths)] = source.rows(
                """SELECT count(*),sum(length(spans)+coalesce(length(teeth),0)
                    +coalesce(length(measurements),0)) FROM observation
                    WHERE recording=(SELECT id FROM recording WHERE name=?) AND inside=0
                    AND high_hz>? AND low_hz<?""",
                (archive.name, made.centre_hz - half, made.centre_hz + half),
            )
            if rows > 10_000 or (lengths or 0) > 1_000_000:
                raise Problem("too_much", "Too many observations. Choose a narrower channel.")
            return survey_annotations(source, archive.name, made, first / archive.rate)
    except sqlite3.Error, ValueError, TypeError, OverflowError, IndexError:
        raise _bad_format() from None


def _cut_notes(
    root: Path, one: Cleared, made: Meta, first: int, stop: int, step: Step
) -> list[dict[str, Any]]:
    """Only output sample bounds, channel edges and labels from the installed taxonomy."""
    if one.archive:
        notes = _survey_notes(one.archive, made, one.clip.first + first)
        first, stop, rate = 0, made.samples, made.rate_hz
    else:
        notes = _annotations(_side(root, one, step), one.clip.stored)
        rate = one.clip.rate_hz
    labels = {kind.label for kind in taxonomy.load().values()}
    half = made.usable_hz // 2
    out = []
    for note in notes:
        step()
        label = note.get("core:label")
        lower, upper = note.get("core:freq_lower_edge"), note.get("core:freq_upper_edge")
        if label not in labels or not _is_number(lower) or not _is_number(upper):
            continue
        low = max(made.centre_hz - half, note["core:freq_lower_edge"])
        high = min(made.centre_hz + half, note["core:freq_upper_edge"])
        begin = note["core:sample_start"]
        end = begin + note.get("core:sample_count", 1)
        if low >= high or max(first, begin) >= min(stop, end):
            continue
        at = min(made.samples - 1, round((max(first, begin) - first) * made.rate_hz / rate))
        last = min(made.samples, round((min(stop, end) - first) * made.rate_hz / rate))
        out.append(
            {
                "core:sample_start": at,
                "core:sample_count": max(1, last - at),
                "core:freq_lower_edge": low,
                "core:freq_upper_edge": high,
                "core:label": label,
            }
        )
    return out


def _cut(root: Path, raw: _Raw, where: Where, low: int, high: int, step: Step) -> bytes:
    one = raw.one
    clip = one.clip
    assert where.first is not None
    end = where.first + where.samples
    first, stop = one.inside(where.first, end)
    centre = (low + high) // 2
    mixer = _MixDown(clip.rate_hz, centre - clip.centre_hz, high - low)
    size = 8 * -((first - stop) // mixer.step)
    # Two USTAR headers, one metadata block and two end blocks, then record padding.
    record = tarfile.RECORDSIZE
    maximum = 100_000_000
    refusal = "This cut would exceed 100 MB. Choose less time or a narrower channel."
    if size + 5 * tarfile.BLOCKSIZE > maximum // record * record:
        raise Problem("too_much", refusal)
    data = io.BytesIO()
    # Match the catalogue's convolution boundaries where a second fits in memory.
    block = min(mixer.block(BLOCK_S), max(1, _BATCH // mixer.step) * mixer.step)
    origin = clip.first if one.archive else 0
    for at in range(first, stop, block):
        step()
        # A step larger than the batch yields just one output sample.
        count = min(block if block <= _BATCH else 1, stop - at)
        begin = max(0, at - mixer.pad)
        limit = min(clip.stored, at + count + mixer.pad)
        parts = (
            one.archive.native(origin + begin, origin + limit, step)
            if one.archive
            else raw.samples(root, begin, limit, step)
        )
        iq = np.concatenate(list(parts))
        if len(iq) != limit - begin:
            raise _bad_format()
        values = mixer.mix(iq, origin + begin, origin + at, count)
        data.write(values.astype("<c8", copy=False).tobytes())
    if data.tell() != size:
        raise _bad_format()
    # Use the same millisecond precision as the catalogue, on the recording clock.
    began = one.utc_at(first)
    start = began.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    made = Meta("cut", "cf32_le", mixer.rate_hz, centre, size // 8, start, "", usable_hz=high - low)
    # Build from scratch. Neither member names nor headers carry source identifiers.
    meta = _text(
        {
            "global": {
                "core:datatype": "cf32_le",
                "core:sample_rate": mixer.rate_hz,
                "core:extensions": [{"name": "airsweeper", "version": "1.0.0", "optional": True}],
                "airsweeper:usable_hz": high - low,
                "core:version": "1.2.0",
                "core:sha512": hashlib.sha512(data.getbuffer()).hexdigest(),
            },
            "captures": [
                {"core:sample_start": 0, "core:frequency": centre, "core:datetime": start}
            ],
            "annotations": _cut_notes(root, one, made, first, stop, step),
        }
    )
    data.seek(0)
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for name, body in [("cut.sigmf-data", data), ("cut.sigmf-meta", io.BytesIO(meta))]:
            entry = tarfile.TarInfo(name)
            entry.size = body.getbuffer().nbytes
            tar.addfile(entry, body)
    if packed.tell() > maximum:
        raise Problem("too_much", refusal)
    return packed.getvalue()


def _keep[T](
    store: OrderedDict[str, T], key: str, value: T, most: int, weigh: Callable[[T], int]
) -> None:
    store[key] = value
    while len(store) > most or (len(store) > 1 and sum(map(weigh, store.values())) > _KEPT_PLACES):
        store.popitem(last=False)


def _text(reply: dict[str, Any]) -> bytes:
    return json.dumps(reply, allow_nan=False, separators=(",", ":")).encode()
