"""Adapt a receive callback to the single-owner session and capture interfaces.

Never block a callback on disk or DSP. A full queue, explicit loss or stalled
producer fails the attempt rather than joining unrelated samples together.
"""

from __future__ import annotations

import queue
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock

import numpy as np

from airsweeper.sources.base import SETTLE_S, Capture, Pace, RadioInfo, SourceError, Writer
from airsweeper.sources.session import IQChunk, SessionConfig
from airsweeper.sources.stay import Stay

WAIT_S = 4.0
MAX_BLOCK = 4 * 1024 * 1024
_MAX_RECORDING_BYTES = 64 * 1024 * 1024
_MAX_RECORDING_BLOCKS = 4096  # bound overhead even for very small callbacks


class PushSource(ABC):
    """Start after configuring the receiver and stop while callbacks are still referenced."""

    stays = True  # capture can write consecutive files from one reception

    @abstractmethod
    def describe(self) -> RadioInfo: ...

    @abstractmethod
    def _begin(self, config: SessionConfig, deliver: Callable[[bytes], None]) -> None: ...

    @abstractmethod
    def _end(self) -> None: ...

    @abstractmethod
    def _tune(self, centre_hz: int) -> None: ...

    @abstractmethod
    def _gain(self, gain: float) -> None: ...

    def start(self, config: SessionConfig) -> Incoming:
        return Incoming(self, config)

    def capture(
        self,
        centre_hz: int,
        rate_hz: int,
        seconds: float,
        gain: float,
        path: Path,
        *,
        stay: Stay | None = None,
    ) -> Capture:
        wanted = round(rate_hz * seconds)
        if wanted < 1:
            raise SourceError("capture needs at least one sample")
        kept = 0
        pace = Pace(rate_hz)
        if stay:
            stay.pace, stay.facts = pace, {"gain": gain}
        with stay or path.open("wb") as out, closing(Writer(out)) as writer:
            stream = self.start(SessionConfig(centre_hz, rate_hz, gain))
            try:
                deadline = time.monotonic() + WAIT_S + 1.5 * seconds
                while kept < wanted:
                    if time.monotonic() >= deadline:
                        raise SourceError("sample capture timed out")
                    data = stream.block()
                    if not kept:
                        start = datetime.now(UTC)
                        began = time.monotonic()
                    count = min(wanted - kept, len(data) // stream.unit)
                    pace.add(count)
                    if writer.problem:
                        raise writer.problem
                    if writer.full():
                        raise SourceError("disk cannot keep up with reception")
                    raw = np.frombuffer(data, stream.dtype, count=count * 2)
                    writer.put(raw.astype(stream.dtype.newbyteorder("<"), copy=False).tobytes())
                    kept += count
                elapsed = time.monotonic() - began
            finally:
                stream.stop()
        if writer.problem:
            raise writer.problem
        dropped, gaps = pace.finish()
        return Capture(kept, dropped, start, elapsed, gaps, gain=gain)


class Incoming(Iterator[IQChunk]):
    def __init__(self, source: PushSource, config: SessionConfig) -> None:
        info = source.describe()
        if config.rate_hz not in info.rates:
            raise SourceError("unsupported receiver sample rate")
        self.dtype = np.dtype(np.int16 if info.format == "ci16_le" else np.float32)
        self.unit = 2 * self.dtype.itemsize
        self.source = source
        self.config = config
        self.first = 0
        self._discarded = 0
        self.stopped = False
        self.failed = False
        self.skip = round(config.rate_hz * SETTLE_S)
        self._accept = Lock()
        # Continuous recording writes synchronously. Allow a second of raw
        # samples plus one callback for block alignment, without pre-filling.
        self._queued = 0
        self._limit = min(_MAX_RECORDING_BYTES, config.rate_hz * self.unit + MAX_BLOCK)
        self.blocks: queue.Queue[bytes] = queue.Queue(
            maxsize=_MAX_RECORDING_BLOCKS if config.recording_buffer else 32
        )
        source._begin(config, self._deliver)

    def _deliver(self, data: bytes) -> None:
        # Selecting the queue and accepting the block are one operation. Never
        # wait for space, call the driver or perform I/O while holding this lock.
        with self._accept:
            if self.stopped or self.failed:
                return
            if not data or len(data) > MAX_BLOCK or len(data) % self.unit:
                self.failed = True
                return
            if self.config.recording_buffer and self._queued + len(data) > self._limit:
                self.failed = True
                return
            try:
                self.blocks.put_nowait(data)
                if self.config.recording_buffer:
                    self._queued += len(data)
            except queue.Full:
                self.failed = True

    def block(self) -> bytes:
        if self.stopped:
            raise StopIteration
        deadline = time.monotonic() + WAIT_S
        while not self.failed:
            try:
                data = self.blocks.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                break
            if self.failed or time.monotonic() > deadline:
                break
            if self.config.recording_buffer:
                with self._accept:
                    self._queued -= len(data)
            skip = min(len(data) // self.unit, self.skip)
            self.skip -= skip
            if self.first:
                self._discarded += skip
            if skip * self.unit < len(data):
                return data[skip * self.unit :]
        if self.config.power == "on":
            self.stop()
        raise SourceError(
            "receiver reported lost or invalid samples" if self.failed else "receiver timed out"
        )

    def __next__(self) -> IQChunk:
        data = self.block()
        if self.unit == 4:
            iq = np.frombuffer(data, np.int16).astype(np.float32).view(np.complex64)
            iq /= 32768.0
        else:
            iq = np.frombuffer(data, np.complex64)
        iq.flags.writeable = False
        self.first += self._discarded
        chunk = IQChunk(self.first, self.config, iq, discarded=self._discarded)
        self._discarded = 0
        self.first += iq.size
        return chunk

    def _changed(self, config: SessionConfig) -> None:
        fresh: queue.Queue[bytes] = queue.Queue(maxsize=self.blocks.maxsize)
        with self._accept:
            old, self.blocks = self.blocks, fresh
            self._queued = 0
            self.config = config
        # Only the reader owns the retired queue now. Count it outside the lock
        # so callbacks for the new tuning can continue during the drain.
        while self.first and not old.empty():
            self._discarded += len(old.get_nowait()) // self.unit
        self.skip = round(config.rate_hz * SETTLE_S)

    def retune(self, centre_hz: int) -> None:
        if self.stopped:
            raise SourceError("receiver stopped")
        if centre_hz != self.config.centre_hz:
            self.source._tune(centre_hz)
            self._changed(replace(self.config, centre_hz=centre_hz))

    def set_gain(self, gain: float) -> None:
        if self.stopped:
            raise SourceError("receiver stopped")
        if gain != self.config.gain:
            self.source._gain(gain)
            self._changed(replace(self.config, gain=gain))

    def stop(self) -> None:
        with self._accept:
            if self.stopped:
                return
            self.stopped = True
        self.source._end()
