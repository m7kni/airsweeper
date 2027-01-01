"""Write a bounded, sealed clip set from one read-only SigMF stream."""

from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import stat
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Generator, Iterable, Iterator
from compression import zstd
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
from scipy import fft

from airsweeper import listen_store, sigmf
from airsweeper.harvest import bundles
from airsweeper.harvest.events import METADATA
from airsweeper.survey import transform_size
from airsweeper.viewer.build_clips import _SCHEMA, write_spectrum
from airsweeper.viewer.media.hidden import CARRIER, Range, reach, union
from airsweeper.viewer.media.survey_source import DB_LOW, DB_STEP, MAX_CUT, Waterfall

if TYPE_CHECKING:
    from airsweeper.harvest.media import Job

_BLOCK = 1 << 18
_ROWS = 2048


class Limit(Exception):
    """The set will not fit without exceeding a byte cap."""


@dataclass(frozen=True, slots=True)
class Item:
    kind: str
    protocol: str
    frequency: int
    first: int | None
    time: datetime
    seconds: float | None
    encrypted: bool
    frame: str
    decoded: bool


def _signature(path: Path) -> tuple[int, ...]:
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("not a regular source")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@dataclass(frozen=True, slots=True)
class Source:
    path: Path
    meta: sigmf.Meta
    side: tuple[int, ...]
    data: tuple[int, ...]

    @classmethod
    def open(cls, path: Path, job: Job, *, parent_start: str | None = None) -> Source:
        side = _signature(path)
        meta = sigmf.read_meta(path, sequential=True)
        if parent_start is not None:
            meta = replace(meta, start=parent_start)
        capture = job.capture or {}
        if not meta.samples and capture.get("samples"):
            meta = replace(meta, samples=capture["samples"])
        if (
            meta.removed
            or not 0 < meta.samples <= 1 << 53
            or (datetime.fromisoformat(meta.start), meta.rate_hz, meta.centre_hz)
            != (job.start, job.rate, job.centre)
            or not math.isclose(meta.seconds, job.seconds, rel_tol=1e-7, abs_tol=1 / meta.rate_hz)
            or capture.get("gaps", [list(gap) for gap in meta.gaps])
            != [list(gap) for gap in meta.gaps]
            or any(not 0 <= at <= meta.samples or lost <= 0 for at, lost in meta.gaps)
            or tuple(sorted({at for at, _ in meta.gaps})) != tuple(at for at, _ in meta.gaps)
            or not math.isfinite(meta.scale * meta.full_scale)
            or min(meta.scale, meta.full_scale) <= 0
            or not 0 <= meta.usable_hz <= meta.rate_hz
        ):
            raise ValueError("source clock or format does not match the search copy")
        return cls(path, meta, side, _signature(path.parent / meta.file))

    def blocks(self, job: Job) -> Generator[np.ndarray]:
        """Authenticate the samples against the loader's capture identity at EOF."""
        raw, disk = hashlib.sha256(), hashlib.sha512()
        for block in sigmf.sequential_blocks(
            self.path.parent, self.meta, _BLOCK, on_bytes=raw.update, on_disk=disk.update
        ):
            if not np.isfinite(block).all():
                raise ValueError("non-finite source samples")
            yield block
        m = self.meta
        if _signature(self.path) != self.side or _signature(self.path.parent / m.file) != self.data:
            raise ValueError("source changed while building")
        identity = {"start": m.start, "hz": m.centre_hz, "fs": m.rate_hz, "samples": m.samples}
        if not any(
            listen_store.identity({**identity, "checksum": digest})[:32] == job.uid.hex
            for digest in (raw.hexdigest(), disk.hexdigest())
        ):
            raise ValueError("source does not match the loaded capture")


def _first(item: Item, source: Source) -> int:
    if item.first is not None:
        return item.first
    return round((item.time - source.meta.utc_at(0)).total_seconds() * source.meta.rate_hz)


def _intersects(span: Range, ranges: list[Range], ends: list[int]) -> bool:
    i = bisect_right(ends, span[0])
    return i < len(ranges) and ranges[i][0] < span[1]


def _cuts(
    source: Source, items: list[Item], blocked: list[Range]
) -> tuple[Iterator[Range], Counter[tuple[str, str, int, str]]]:
    m = source.meta
    # Metadata-only retention belongs to the broadcast or cellular observation,
    # not to other readers that happen to share its time or passband.
    restricted = union(
        (max(0, first), min(m.samples, stop))
        for first, stop in blocked
        if first < m.samples and stop > 0 and first < stop
    )
    restricted_ends = [b for _, b in restricted]

    # Keep encryption finite in time and local in frequency. In particular, an
    # untimed item must never turn into a whole-recording veto.
    secret = []
    for one in items:
        if not one.encrypted:
            continue
        first, stop = reach(
            _first(one, source), one.seconds, m.rate_hz, one.kind == "call", one.protocol, one.frame
        )
        span = max(0, first), min(m.samples, stop)
        if span[0] < span[1]:
            secret.append((one.frequency, *span))
    secret.sort()
    secret_freqs = [freq for freq, _, _ in secret]
    encrypted_cache: dict[int, tuple[list[Range], list[int]]] = {}

    def encrypted_at(freq: int) -> tuple[list[Range], list[int]]:
        if freq not in encrypted_cache:
            left = bisect_left(secret_freqs, freq - CARRIER)
            right = bisect_right(secret_freqs, freq + CARRIER)
            ranges = union((first, stop) for _, first, stop in secret[left:right])
            encrypted_cache[freq] = ranges, [stop for _, stop in ranges]
        return encrypted_cache[freq]

    skips: Counter[tuple[str, str, int, str]] = Counter()
    spans = []
    width = m.usable_hz or m.rate_hz
    for one in items:
        first = _first(one, source)
        # Untimed checked frames get a short piece either side of their sample.
        length = round((one.seconds or 0) * m.rate_hz)
        if length > 0:
            span = first, min(m.samples, first + length)
        else:
            pad = m.rate_hz // 20
            span = max(0, first - pad), min(m.samples, first + pad)
        encrypted, encrypted_ends = encrypted_at(one.frequency)
        if one.encrypted or _intersects(span, encrypted, encrypted_ends):
            reason = "encrypted"
        elif one.protocol in METADATA and _intersects(span, restricted, restricted_ends):
            reason = "metadata only"
        elif not one.decoded:
            continue
        elif not 0 <= first < m.samples or (one.first is None and m.gaps):
            reason = "sample location unavailable"
        elif abs(one.frequency - m.centre_hz) * 2 > width:
            reason = "outside usable width"
        else:
            spans.append(span)
            continue
        skips[one.kind, one.protocol, one.frequency, reason] += 1

    def pieces() -> Iterator[Range]:
        gaps = iter(at for at, _ in m.gaps)
        gap = next(gaps, m.samples)
        for first, stop in union(spans):
            while first < stop:
                while gap <= first:
                    gap = next(gaps, m.samples)
                end = min(stop, gap, first + min(m.rate_hz, MAX_CUT))
                yield first, end
                first = end

    return pieces(), skips


class Cuts:
    """Accumulate at most one short cut at a time from the same stream as the spectrum."""

    def __init__(self, folder: Path, source: Source, cuts: Iterator[Range], budget: int) -> None:
        self.folder = folder
        folder.mkdir(mode=0o700)
        self.meta = source.meta
        self.cuts = cuts
        self.cut = next(cuts, None)
        self.buffer = bytearray()
        self.rows: list[tuple] = []
        self.left = budget

    def feed(self, at: int, values: np.ndarray) -> None:
        while self.cut is not None:
            first, stop = self.cut
            end = min(at + len(values), stop)
            if end <= first:
                return
            iq = values[max(0, first - at) : end - at].view(np.float32)
            self.buffer.extend(np.rint(np.clip(iq, -1, 1) * 32767).astype("<i2").tobytes())
            if end < stop:
                return
            self.write(first, stop)
            self.cut = next(self.cuts, None)

    def write(self, first: int, stop: int) -> None:
        m = self.meta
        body = zstd.compress(self.buffer)
        self.buffer.clear()
        digest = hashlib.sha256(body).hexdigest()
        key = hashlib.sha256(f"{first}:{stop}:{digest}".encode()).hexdigest()
        start = m.utc_at(first).isoformat()
        side = json.dumps(
            {
                "global": {
                    "core:datatype": "ci16_le",
                    "core:sample_rate": m.rate_hz,
                    "airsweeper:scale": 32767 / m.full_scale,
                    "airsweeper:full_scale": m.full_scale,
                },
                "captures": [
                    {"core:sample_start": 0, "core:frequency": m.centre_hz, "core:datetime": start}
                ],
            }
        ).encode()
        self.left -= len(body) + len(side)
        if self.left < 0:
            raise Limit
        (self.folder / f"{key}.sigmf-data.zst").write_bytes(body)
        (self.folder / f"{key}.sigmf-meta").write_bytes(side)
        size = stop - first
        self.rows.append(
            (
                key,
                m.centre_hz,
                m.usable_hz or m.rate_hz,
                m.rate_hz,
                size,
                first,
                size,
                start,
                32767 / m.full_scale,
                len(body),
                digest,
                0,
            )
        )


def _spectrum(source: Source, blocks: Iterable[np.ndarray], clips: Cuts) -> Waterfall:
    m = source.meta
    # Average every stored sample in at most _ROWS rows. No transform crosses a gap.
    size = min(8192, transform_size(m.rate_hz))
    row_size = max(size, -(-m.samples // (size * _ROWS)) * size)
    power = np.zeros((-(-m.samples // row_size), size), np.float32)
    count = np.zeros(len(power), np.float32)
    win = np.hanning(size + 1)[:-1].astype(np.float32)
    window_sum = win.sum()
    gaps = iter(at for at, _ in m.gaps)
    gap = next(gaps, m.samples)
    at = 0
    for block in blocks:
        clips.feed(at, block)
        stop = at + len(block)
        while at < stop:
            while gap <= at:
                gap = next(gaps, m.samples)
            row = at // row_size
            end = min(stop, (row + 1) * row_size, gap)
            iq = block[len(block) + at - stop : len(block) + end - stop]
            padded = -len(iq) % size
            if padded:
                iq = np.pad(iq, (0, padded))
            windows = iq.reshape(-1, size) * win
            if padded:
                # A short final window may have fewer samples than one transform.
                # Centre them before windowing (a one-sample piece must not vanish).
                tail = np.roll(iq[-size:], padded // 2)
                weights = win[padded // 2 : padded // 2 + size - padded]
                windows[-1] = tail * win * (window_sum / weights.sum())
            spectra = fft.fft(windows, axis=1, overwrite_x=True)
            power[row] += (spectra.real**2 + spectra.imag**2).sum(axis=0)
            count[row] += len(spectra)
            at = end
    if at != m.samples or clips.cut is not None:
        raise ValueError("source sample count changed")
    power /= count[:, None] * window_sum**2
    power += 1e-20
    np.log10(power, out=power)
    power *= 10 / DB_STEP
    power -= DB_LOW / DB_STEP
    np.rint(power, out=power)
    np.clip(power, 0, 255, out=power)
    cells = fft.fftshift(power.astype(np.uint8), axes=1)
    return Waterfall(cells, m.centre_hz, m.rate_hz, m.seconds, m.seconds / len(cells))


def build(
    folder: Path,
    plan: str,
    job: Job,
    source: Source,
    items: list[Item],
    blocked: list[Range],
    budget: int,
) -> tuple[int, Counter[str]]:
    """Write the documented format. The caller publishes only after the receipt is rechecked."""
    cuts, skips = _cuts(source, items, blocked)
    clips = Cuts(folder / "clips", source, cuts, budget)
    with closing(source.blocks(job)) as blocks:
        water = _spectrum(source, blocks, clips)
    m = source.meta
    write_spectrum(folder, water, m.gaps)
    info = {
        "plan": plan,
        "ordinal": job.ordinal,
        "attempt": job.attempt,
        "recording_uid": job.uid.hex.ljust(64, "0"),
        "source_start": m.start,
        "source_rate_hz": m.rate_hz,
        "source_centre_hz": m.centre_hz,
        "source_samples": m.samples,
    }
    with closing(sqlite3.connect(folder / "clips.db")) as db, db:
        db.executescript(_SCHEMA)
        db.executemany(
            "INSERT INTO info VALUES (?,?)", ((k, json.dumps(v)) for k, v in info.items())
        )
        db.executemany("INSERT INTO clip VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", clips.rows)
        db.executemany(
            "INSERT INTO skipped VALUES (?,?,?,?,?)", ((*k, n) for k, n in skips.items())
        )
    files = sorted(p for p in folder.rglob("*") if p.is_file())
    manifest = json.dumps(
        {"files": {p.relative_to(folder).as_posix(): bundles.sha(p) for p in files}}
    ).encode()
    size = sum(p.stat().st_size for p in files) + len(manifest)
    if size > budget:
        raise Limit
    (folder / "manifest.json").write_bytes(manifest)
    for path in (*files, folder / "manifest.json"):
        with path.open("rb") as file:
            os.fsync(file.fileno())
    for path in (folder / "clips", folder / "spectrum", folder):
        sigmf.sync_folder(path)
    counts: Counter[str] = Counter(skipped=sum(skips.values()), clips=len(clips.rows))
    for (_, _, _, reason), n in skips.items():
        counts[reason.replace(" ", "_")] += n
    return size, counts
