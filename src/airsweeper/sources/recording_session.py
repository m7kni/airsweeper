"""Record a single-owner IQ stream without stopping it between clips.

The owner keeps pulling chunks during and between recordings. The ring holds
only whole complex samples, not references to potentially much larger chunks.
Writes are synchronous: a hardware producer would need its own bounded queue.
"""

from __future__ import annotations

import math
import os
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

import numpy as np

from airsweeper import sigmf
from airsweeper.sources.base import RadioInfo, SourceError
from airsweeper.sources.session import IQChunk, SessionConfig, SourceSession, applied_config

DEFAULT_PRE_TRIGGER_S = 30
DEFAULT_MAX_BYTES = 512_000_000
_BLOCK_SAMPLES = 16384


def _decode(raw: np.ndarray, format_: str, scale: float) -> np.ndarray:
    # Match SigMF Reader's float32 multiplication, including non-standard scales.
    values = raw.astype("<f4")
    if format_ == "cu8":
        values -= 127.5
    values *= 1.0 / scale
    return values


def _encode(iq: np.ndarray, format_: str, scale: float) -> np.ndarray | None:
    """Return integers only if reading them back reproduces every float bit."""
    dtype = sigmf.DTYPES[format_]
    bounds = np.iinfo(dtype.str)
    with np.errstate(over="ignore", invalid="ignore"):
        values = iq.view("<f4") * scale
        if format_ == "cu8":
            values += 127.5
        np.rint(values, out=values)
    if not (values.min() >= bounds.min and values.max() <= bounds.max):
        return None
    raw = values.astype(dtype)
    decoded = _decode(raw, format_, scale)
    return raw if np.array_equal(decoded.view("<u4"), iq.view("<u4")) else None


def _expand(out: BinaryIO, format_: str, scale: float) -> None:
    """Widen the exact prefix backwards in place, never holding a second clip."""
    dtype = sigmf.DTYPES[format_]
    remaining = out.tell() // dtype.itemsize
    while remaining:
        count = min(remaining, 2 * _BLOCK_SAMPLES)
        remaining -= count
        out.seek(remaining * dtype.itemsize)
        raw = np.frombuffer(out.read(count * dtype.itemsize), dtype, count=count)
        out.seek(remaining * 4)
        out.write(memoryview(_decode(raw, format_, scale)).cast("B"))
    out.seek(0, os.SEEK_END)


class RecordingSession(Iterator[IQChunk]):
    """Take ownership of a fresh session. All controls act between reads.

    The sample clock starts at epoch. A clip includes up to pre_trigger_s of
    history, limited by max_bytes and the last tuning change. Stop a clip
    before changing gain or frequency: each SigMF pair has one tuning.
    """

    def __init__(
        self,
        stream: SourceSession,
        config: SessionConfig,
        *,
        epoch: datetime,
        synthetic: bool,
        label: str = "",
        pre_trigger_s: float = DEFAULT_PRE_TRIGGER_S,
        max_bytes: int = DEFAULT_MAX_BYTES,
    ) -> None:
        if epoch.utcoffset() is None:
            raise SourceError("session epoch must include a time zone")
        if not 1000 <= config.rate_hz <= 1_000_000_000:
            raise SourceError("sample rate is outside the SigMF reader range")
        if not math.isfinite(pre_trigger_s) or pre_trigger_s < 0 or max_bytes < 0:
            raise SourceError("invalid pre-trigger duration or byte limit")
        capacity = round(min(max_bytes // 8, pre_trigger_s * config.rate_hz))
        self._ring = np.empty(capacity, dtype="<c8")
        self._stream = stream
        # Only unprocessed streams with a receiver declaration can opt in.
        self._native: RadioInfo | None = getattr(stream, "native_info", None)
        self._config = applied_config(stream, config)
        self._epoch = epoch.astimezone(UTC)
        self._synthetic = synthetic
        self._label = label or ("synthetic" if synthetic else "stream")
        self._end = self._held = 0
        self._settling = False
        self._out: BinaryIO | None = None
        self._stopped = False

    @property
    def config(self) -> SessionConfig:
        """The tuning applied to the next clip, including any receiver gain limits."""
        return self._config

    @property
    def buffer_bytes(self) -> int:
        """Return the allocated IQ history size, excluding the current read."""
        return self._ring.nbytes

    def _check_idle(self) -> None:
        if self._stopped:
            raise SourceError("session has stopped")
        if self._out is not None:
            raise SourceError("stop recording first")

    def retune(self, centre_hz: int) -> None:
        """Drop history only after a successful change of centre."""
        self._check_idle()
        self._stream.retune(centre_hz)
        if centre_hz != self._config.centre_hz:
            self._config = applied_config(self._stream, replace(self._config, centre_hz=centre_hz))
            self._held = 0
            self._settling = True

    def set_gain(self, gain: float) -> None:
        """Drop history only after a successful change of gain."""
        self._check_idle()
        self._stream.set_gain(gain)
        if gain != self._config.gain:
            # Even a request rounded back to the same step can restart settling.
            self._config = applied_config(self._stream, replace(self._config, gain=gain))
            self._held = 0
            self._settling = True

    def __next__(self) -> IQChunk:
        if self._stopped:
            raise StopIteration
        try:
            chunk = next(self._stream, None)
            if chunk is None:
                raise SourceError("unexpected end of recording session")
            # Only an idle control can authorise a discard, on its first read.
            # A real loss in the same interval must still fail the recording.
            if (
                chunk.config != self._config
                or chunk.first != self._end + chunk.discarded
                or chunk.discarded < 0
                or (chunk.discarded and not self._settling)
            ):
                raise SourceError("unexpected tuning or gap in recording session")
            self._settling = False
            self._end = chunk.first
            if chunk.discarded and self._out is not None:
                # Triggered immediately after the change, before the first IQ.
                # There is no previous history or clip data at this tuning.
                self._first = chunk.first
            iq = np.ascontiguousarray(chunk.iq, dtype="<c8")
            if self._out is not None:
                self._write(self._out, iq)
            size = self._ring.size
            if size:
                tail = iq[-size:]
                index = (self._end + iq.size - tail.size) % size
                split = min(size - index, tail.size)
                self._ring[index : index + split] = tail[:split]
                self._ring[: tail.size - split] = tail[split:]
                self._held = min(size, self._held + iq.size)
            self._end += iq.size
            return chunk
        except SourceError, OSError, ValueError, MemoryError:
            self.abort()
            raise

    def _write(self, out: BinaryIO, iq: np.ndarray) -> None:
        for start in range(0, iq.size, _BLOCK_SAMPLES):
            block = iq[start : start + _BLOCK_SAMPLES]
            if self._format != "cf32_le":
                raw = _encode(block, self._format, self._scale)
                if raw is not None:
                    out.write(memoryview(raw).cast("B"))
                    continue
                _expand(out, self._format, self._scale)
                self._format, self._scale = "cf32_le", 1.0
            out.write(memoryview(block).cast("B"))

    def abort(self) -> None:
        """Keep the partial file but never publish it as a successful gap-free clip."""
        try:
            if self._out is not None:
                self._out.close()
        finally:
            self._out = None
            self.stop()

    def start_recording(self, folder: Path) -> None:
        """Write available history, then append each subsequent read exactly once."""
        self._check_idle()
        self._first = self._end - self._held
        # The first sample time may not be known until the next read.
        self._part = folder / f"{uuid4().hex}.part"
        self._format, self._scale = "cf32_le", 1.0
        info = self._native
        if info is not None and info.format in ("ci16_le", "ci8", "cu8"):
            self._format = info.format
            self._scale = info.full_scale or sigmf.FULL_SCALE[info.format]
        out = self._part.open("x+b")
        try:
            if self._held:
                index = self._first % self._ring.size
                split = min(self._ring.size - index, self._held)
                self._write(out, self._ring[index : index + split])
                self._write(out, self._ring[: self._held - split])
        except OSError, ValueError, MemoryError:
            out.close()
            raise
        self._out = out

    def active_part(self) -> tuple[Path, int]:
        """Return the staging path and borrowed descriptor until stop or abort."""
        if self._out is None:
            raise SourceError("not recording")
        return self._part, self._out.fileno()

    def stop_recording(self) -> sigmf.Meta | None:
        """Publish the pair and keep reading. An empty clip leaves no files."""
        if self._out is None:
            raise SourceError("not recording")
        out, self._out = self._out, None
        samples = self._end - self._first
        with out:
            out.flush()
            os.fsync(out.fileno())
        if not samples:
            self._part.unlink()
            return None
        start = self._epoch + timedelta(seconds=self._first / self._config.rate_hz)
        radio = "synthetic" if self._synthetic else "stream"
        name = sigmf.recording_name(start, self._config.centre_hz, radio)
        # Two triggers can share the same first sample while history fills.
        data = self._part.with_name(f"{name}_{self._part.stem}.sigmf-data")
        self._part.rename(data)
        reductions = self._config.reductions
        meta = sigmf.Meta(
            name=data.stem,
            format=self._format,
            full_scale=self._scale,
            rate_hz=self._config.rate_hz,
            centre_hz=self._config.centre_hz,
            samples=samples,
            start=start.isoformat(),
            file=data.name,
            radio=self._label,
            gain=self._config.gain if reductions is None else None,
            rf_chain=(
                self._config.power_facts()
                | {"gains": reductions.stages(), "agc": reductions.ifgr is None}
                if reductions is not None
                else self._config.power_facts() or None
            ),
            dropped=0 if self._synthetic else None,
            synthetic=self._synthetic,
        )
        sigmf.write_meta(data.parent, meta)
        return meta

    def stop(self) -> None:
        """Finish any clip, stop the stream and free the history."""
        if not self._stopped:
            self._stopped = True
            try:
                if self._out is not None:
                    self.stop_recording()
            finally:
                self._ring = np.empty(0, dtype="<c8")
                self._stream.stop()
