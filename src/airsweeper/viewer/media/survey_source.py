"""Read the recorder's archive and saved survey without following links out of its data folder."""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import stat
import zlib
from collections.abc import Iterator
from compression import zstd
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any
from zipfile import BadZipFile, ZipFile

import numpy as np

from airsweeper.sigmf import DTYPES, FULL_SCALE, Meta, _captures
from airsweeper.survey import VERSION
from airsweeper.viewer import files
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.files import Step

MAX_CUT = 1 << 20  # samples, for a short full-band cut
TILE = 256
DB_LOW, DB_STEP = -150.0, 1 / 1.5  # Survey.save quantisation


def bad_source() -> Problem:
    return Problem("bad_format", "The survey recording does not have the expected format.", 500)


def source_name(name: str) -> str:
    if not name or name.startswith(".") or any(c in name for c in "/\\\0"):
        raise files._refused()
    return name


def _read(root: Path, parts: tuple[str, ...], most: int, step: Step) -> bytearray:
    data = bytearray()
    files._scan(root, parts, most, step, data.extend)
    return data


def _signature(fd: int) -> tuple[int, ...]:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise files._refused()
    return (info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_dev, info.st_ino)


_RESCALE = {"cf32_le", "cf32_be", "ci32_le"}


def _check_captures(captures: list[dict[str, Any]], info: dict[str, Any], meta: Meta) -> None:
    """Check the recorder's gap index without reopening an untrusted sidecar by path."""
    origin = captures[0].get("core:global_index")
    reference = info.get("airsweeper:index_reference")
    if (
        reference not in (None, "hardware", "relative")
        or (reference == "hardware" and origin is None)
        or (origin is not None and (type(origin) is not int or origin < 0))
    ):
        raise ValueError
    if len(captures) == 1 and reference != "relative":
        return  # Older sidecars have placed gaps but no capture index.
    if reference != "relative":
        meta = replace(meta, global_index=origin)
    expected = _captures(meta, index_gaps=True)
    for entry, wanted in zip(captures, expected, strict=True):
        if not isinstance(entry, dict):
            raise TypeError
        core = {key: value for key, value in entry.items() if key.startswith("core:")}
        if core != wanted or any(
            type(core[key]) is not type(value) for key, value in wanted.items()
        ):
            raise ValueError


@dataclass(frozen=True, slots=True)
class Archive:
    """A single tuning with a bounded, random-access frame index."""

    root: Path
    name: str
    signature: tuple[int, ...]
    side_digest: str
    format: str
    rate: int
    centre: int
    width: int
    samples: int
    start: datetime
    scale: float  # CI16 output units per original unit
    full_scale: float
    input_scale: float
    offsets: tuple[int, ...]
    gaps: tuple[tuple[int, int], ...]

    @staticmethod
    def parts(name: str) -> tuple[str, ...]:
        return "recordings", f"{name}.sigmf-data.zst"

    @classmethod
    def open(cls, root: Path, name: str, step: Step) -> Archive:
        name = source_name(name)
        side = _read(root, ("recordings", f"{name}.sigmf-meta"), 1 << 20, step)
        try:
            doc = json.loads(side)
            g = doc["global"]
            captures = doc["captures"]
            if not isinstance(captures, list) or not captures or not isinstance(captures[0], dict):
                raise ValueError
            capture = captures[0]
            fmt = g["core:datatype"]
            rate, samples = g["core:sample_rate"], g["airsweeper:samples"]
            centre = capture["core:frequency"]
            start = datetime.fromisoformat(capture["core:datetime"])
            width = g.get("airsweeper:usable_hz") or rate
            full = float(g.get("airsweeper:full_scale", FULL_SCALE[fmt]))
            scale = float(g.get("airsweeper:scale", 1))
            if g.get("airsweeper:removed"):
                raise Problem("original_removed", "The original recording was removed.", 404)
            if (
                any(type(n) is not int for n in (rate, samples, centre, width))
                or not (1000 <= rate <= 1 << 24 and 0 < samples <= (1 << 16) * rate)
                or not (0 <= centre <= 1 << 53 and 0 < width <= rate)
                or type(capture["core:sample_start"]) is not int
                or capture["core:sample_start"] != 0
                or start.utcoffset() is None
                or g.get("core:num_channels", 1) != 1
                or g.get("airsweeper:file") != cls.parts(name)[-1]
                or not (math.isfinite(scale * full) and 1e-20 <= scale * full <= 1e20)
                or min(scale, full) <= 0
            ):
                raise ValueError
            offsets = tuple(g["airsweeper:frames"])
            gaps = tuple((a, b) for a, b in g.get("airsweeper:gaps", ()))
            if (
                len(offsets) != -(-samples // rate)
                or offsets[0] != 0
                or any(type(at) is not int for at in offsets)
                or any(
                    type(a) is not int or type(b) is not int or not 0 <= a <= samples or b < 1
                    for a, b in gaps
                )
            ):
                raise ValueError
            meta = Meta(
                name,
                fmt,
                rate,
                centre,
                samples,
                capture["core:datetime"],
                g["airsweeper:file"],
                gaps=gaps,
            )
            _check_captures(captures, g, meta)
            if fmt in _RESCALE:
                output_scale = 32767 / full
            elif fmt == "cu8":
                output_scale = scale * 2
            elif fmt in ("ci8", "ci16_le", "ci16_be"):
                output_scale = scale
            else:
                raise ValueError
            if not math.isfinite(output_scale):
                raise ValueError
        except ValueError, TypeError, KeyError, OverflowError, RecursionError:
            raise bad_source() from None
        fd = files._open(root, cls.parts(name), step)
        try:
            signature = _signature(fd)
        finally:
            os.close(fd)
        offsets = (*offsets, signature[0])
        if any(not 0 < b - a <= (80 << 20) for a, b in pairwise(offsets)):
            raise bad_source()
        digest = hashlib.sha256(side).hexdigest()
        return cls(
            root,
            name,
            signature,
            digest,
            fmt,
            rate,
            centre,
            width,
            samples,
            start,
            output_scale,
            full,
            scale,
            offsets,
            gaps,
        )

    def utc_at(self, sample: int) -> datetime:
        """Map a stored sample to the recorder clock, including loss at the boundary."""
        lost = sum(count for at, count in self.gaps if at <= sample)
        try:
            return self.start + timedelta(seconds=(sample + lost) / self.rate)
        except OverflowError:
            raise bad_source() from None

    def continuous(self, first: int, stop: int) -> bool:
        return not any(first < at < stop for at, _ in self.gaps)

    def blocks(self, first: int, stop: int, step: Step) -> Iterator[bytes]:
        """Give interleaved CI16, never reading beyond the selected archive frames."""
        for values in self._values(first, stop, step):
            if self.format == "cu8":
                values = values.astype(np.int16) * 2 - 255
            elif self.format in _RESCALE:
                values = np.rint(
                    np.clip(values.astype(float) / (self.full_scale * self.input_scale), -1, 1)
                    * 32767
                )
            yield values.astype("<i2", copy=False).tobytes()

    def native(self, first: int, stop: int, step: Step) -> Iterator[np.ndarray]:
        """Normalise original samples for the cut mixer without a CI16 preview conversion."""
        for values in self._values(first, stop, step):
            scaled = values.astype(np.float32)
            if self.format == "cu8":
                scaled -= 127.5
            scaled *= 1.0 / (self.input_scale * self.full_scale)
            if not np.isfinite(scaled).all():
                raise bad_source()
            yield scaled.view(np.complex64)

    def _values(self, first: int, stop: int, step: Step) -> Iterator[np.ndarray]:
        """Read the checked interleaved values of the selected range in their stored type."""
        if not 0 <= first < stop <= self.samples or stop - first > MAX_CUT:
            raise bad_source()
        side = _read(self.root, ("recordings", f"{self.name}.sigmf-meta"), 1 << 20, step)
        if hashlib.sha256(side).hexdigest() != self.side_digest:
            raise files._changed()
        fd = files._open(self.root, self.parts(self.name), step)
        try:
            if _signature(fd) != self.signature:
                raise files._changed()
            for index in range(first // self.rate, (stop - 1) // self.rate + 1):
                start = index * self.rate
                offset, limit = self.offsets[index : index + 2]
                packed = bytearray()
                while offset < limit:
                    step()
                    part = os.pread(fd, min(files.CHUNK, limit - offset), offset)
                    if not part:
                        raise files._changed()
                    packed += part
                    offset += len(part)
                dtype = DTYPES[self.format]
                size = 2 * dtype.itemsize * min(self.rate, self.samples - start)
                step()
                try:
                    if zstd.get_frame_info(packed).decompressed_size != size or zstd.get_frame_size(
                        packed
                    ) != len(packed):
                        raise bad_source()
                    raw = zstd.decompress(packed)
                except zstd.ZstdError:
                    raise bad_source() from None
                if len(raw) != size:
                    raise bad_source()
                if _signature(fd) != self.signature:
                    raise files._changed()
                values = np.frombuffer(raw, dtype)[2 * max(0, first - start) : 2 * (stop - start)]
                if dtype.kind == "f" and not np.isfinite(values).all():
                    raise bad_source()
                yield values
        finally:
            os.close(fd)

    def side(self) -> dict[str, Any]:
        """Metadata for the translated bytes, without the source's free text or annotations."""
        return {
            "global": {
                "core:datatype": "ci16_le",
                "core:sample_rate": self.rate,
                "airsweeper:full_scale": self.full_scale,
            }
        }


def _array(zip_: ZipFile, name: str, dtype: str, most: int) -> np.ndarray:
    """Check NPY shape and size before constructing an array, even for a damaged archive."""
    with zip_.open(f"{name}.npy") as member:
        if np.lib.format.read_magic(member) != (1, 0):
            raise ValueError
        shape, fortran, found = np.lib.format.read_array_header_1_0(member)
        size = math.prod(shape)
        if fortran or found != np.dtype(dtype) or not 0 < size <= most:
            raise ValueError
        data = member.read(size * found.itemsize + 1)
        if len(data) != size * found.itemsize:
            raise ValueError
    return np.frombuffer(data, found).reshape(shape)


@dataclass(frozen=True, slots=True)
class Waterfall:
    cells: np.ndarray
    centre: int
    rate: int
    seconds: float
    row_seconds: float

    @staticmethod
    def signature(root: Path, name: str, step: Step) -> tuple[int, ...]:
        fd = files._open(root, ("spectra", f"{source_name(name)}.npz"), step)
        try:
            return _signature(fd)
        finally:
            os.close(fd)

    @classmethod
    def open(cls, root: Path, name: str, step: Step) -> Waterfall:
        part = ("spectra", f"{source_name(name)}.npz")
        data = _read(root, part, 32 << 20, step)
        try:
            with ZipFile(io.BytesIO(data)) as zip_:
                if _array(zip_, "version", "<i8", 1).item() != VERSION:
                    raise ValueError
                centre, rate, seconds, _, _, row, _, _ = _array(zip_, "numbers", "<f8", 8)
                step()
                cells = _array(zip_, "waterfall", "u1", 16 << 20)
            if (
                cells.ndim != 2
                or not 1000 <= rate <= 1 << 24
                or not 0 <= centre <= 1 << 53
                or not 0 < seconds <= (1 << 16)
                or not 0 < row <= seconds
                or abs(seconds - cells.shape[0] * row) > row
                or centre != int(centre)
                or rate != int(rate)
            ):
                raise ValueError
        except BadZipFile, ValueError, KeyError, TypeError, EOFError, zlib.error, OverflowError:
            raise bad_source() from None
        return cls(cells, int(centre), int(rate), float(seconds), float(row))

    def level(self) -> dict[str, Any]:
        rows, bins = self.cells.shape
        return {
            "bins": bins,
            "rows": rows,
            "bin_hz": self.rate / bins,
            "row_seconds": self.row_seconds,
            "planes": ["mean"],
        }
