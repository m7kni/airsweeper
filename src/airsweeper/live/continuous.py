"""A bounded producer between a streaming driver and the live command loop."""

from __future__ import annotations

import queue
import threading
import time
from collections import deque
from collections.abc import Iterator

import numpy as np

from airsweeper.config import Radio
from airsweeper.reductions import Reductions
from airsweeper.sigmf import DTYPES, FULL_SCALE
from airsweeper.sources import Locked, SourceError
from airsweeper.sources.base import Capture, RadioInfo
from airsweeper.sources.sdrplay import set_reductions
from airsweeper.sources.session import SessionConfig, applied_config

BLOCK = 1 << 20


def native(iq: np.ndarray, info: RadioInfo) -> bytes:
    """Undo the driver's normalisation for the existing live and SigMF readers."""
    if info.format == "cf32_le":
        return iq.astype("<c8", copy=False).tobytes()
    dtype = DTYPES[info.format]
    scale = info.full_scale or FULL_SCALE[info.format]
    values = iq.view(np.float32) * scale
    if info.format == "cu8":
        values += 127.5
    bounds = np.iinfo(dtype.str)
    return np.clip(np.rint(values), bounds.min, bounds.max).astype(dtype).tobytes()


class Continuous:
    """One producer owns the session. Recording controls only see consumed blocks."""

    result: Capture | None = None

    def __init__(
        self, source: Locked, config: SessionConfig, info: RadioInfo, radio: Radio
    ) -> None:
        self.bytes = 0
        self.problem = ""
        self.first = self._began = 0.0
        self._seen = time.monotonic()
        self._rate = config.rate_hz * 2 * DTYPES[info.format].itemsize
        self._done = threading.Event()
        self._ready = threading.Event()
        self._config: SessionConfig | None = None
        self._adjust: queue.SimpleQueue[Reductions] = queue.SimpleQueue()
        self._queue: queue.Queue[bytes] = queue.Queue(maxsize=32)
        self._history: deque[bytes] = deque()
        self.held = 0
        unit = 2 * DTYPES[info.format].itemsize
        self._limit = (
            int(min(radio.history_bytes // unit, radio.pre_trigger_s * config.rate_hz)) * unit
        )
        self._thread = threading.Thread(
            target=self._produce, args=(source, config, info), daemon=True
        )
        self._thread.start()

    def tuning(self, timeout: float) -> SessionConfig:
        """Publish no recording facts before the driver confirms its gain."""
        if not self._ready.wait(timeout):
            self._done.set()
            raise SourceError("receiver start timed out")
        if self._config is None:
            raise SourceError(self.problem or "receiver did not start")
        return self._config

    def adjust(self, choice: Reductions, timeout: float) -> SessionConfig:
        """Change stages between reads. The consumer waits and cannot be recording."""
        self._ready.clear()
        self._config = None
        self._adjust.put(choice)
        if self.ended():
            raise SourceError(self.problem or "receiver stopped")
        applied = self.tuning(timeout)
        # No samples from before the change belong in a new clip or its clock.
        self._history.clear()
        self.held = self.bytes = 0
        self.first = self._began = 0.0
        self._seen = time.monotonic()
        return applied

    def _produce(self, source: Locked, config: SessionConfig, info: RadioInfo) -> None:
        try:
            stream = source.start(config)
            try:
                config = applied_config(stream, config)
                self._config = config
                self._ready.set()
                expected = 0
                while not self._done.is_set():
                    changing = not self._adjust.empty()
                    if changing:
                        set_reductions(stream, self._adjust.get_nowait())
                        config = applied_config(stream, config)
                        while not self._queue.empty():
                            self._queue.get_nowait()
                        self._config = config
                        self._ready.set()
                    chunk = next(stream, None)
                    if changing and chunk is not None:
                        expected += chunk.discarded  # deliberate settling, not a gap
                    if (
                        chunk is None
                        or chunk.first != expected
                        or chunk.config != config
                        or not chunk.iq.size
                    ):
                        raise SourceError("gap or unexpected end of live stream")
                    expected += chunk.iq.size
                    data = native(chunk.iq, info)
                    for offset in range(0, len(data), BLOCK):
                        while not self._done.is_set() and self._adjust.empty():
                            try:
                                self._queue.put(data[offset : offset + BLOCK], timeout=0.05)
                            except queue.Full:
                                continue
                            break
            finally:
                stream.stop()
        except (OSError, ValueError, SourceError) as error:
            self.problem = str(error) or type(error).__name__
        finally:
            if not self._done.is_set() and not self.problem:
                self.problem = "live driver stopped unexpectedly"
            self._ready.set()

    def read(self) -> bytes:
        try:
            data = self._queue.get_nowait()
        except queue.Empty:
            return b""
        self._seen = time.monotonic()
        if not self.first:
            self.first, self._began = time.time() - len(data) / self._rate, self._seen
        self.bytes += len(data)
        return data

    def remember(self, data: bytes) -> None:
        if not self._limit:
            return
        self._history.append(data)
        self.held += len(data)
        while self.held > self._limit:
            oldest = self._history.popleft()
            extra = self.held - self._limit
            if len(oldest) > extra:
                self._history.appendleft(oldest[extra:])
            self.held -= min(extra, len(oldest))

    def history(self, count: int) -> Iterator[bytes]:
        """Yield exactly the last count bytes in sample order, without copying the ring."""
        skip = self.held - count
        for block in self._history:
            if skip < len(block):
                yield block[skip:]
            skip = max(0, skip - len(block))

    def ended(self) -> bool:
        return not self._thread.is_alive()

    def ahead(self, bytes_a_second: float) -> float:
        return self.bytes / bytes_a_second - (time.monotonic() - self._began) if self.first else 0.0

    def stalled(self, timeout: float) -> bool:
        return time.monotonic() - self._seen > timeout

    def close(self, timeout: float) -> bool:
        self._done.set()
        self._thread.join(timeout)
        return self.ended()
