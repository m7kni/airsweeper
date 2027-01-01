"""One long reception written as consecutive files, cut between two samples while the radio runs."""

from __future__ import annotations

import io
import time
from collections.abc import Iterator, Sequence
from concurrent.futures import Future, wait
from datetime import UTC, datetime
from itertools import accumulate
from pathlib import Path
from threading import Event
from typing import IO, Any

from airsweeper.sources.base import TAIL_S, Capture, Pace, SourceError

LOOK_S = TAIL_S + 1.0  # the clock needs this much of the next file to judge the end of one
QUIET_S = 15.0  # a radio that gives nothing for this long has stopped


class Stopped(OSError):
    """The recorder ended the stay. Drivers pass on a problem of the writer, so it reaches them."""


class Stay(io.RawIOBase):
    """What a driver writes to instead of a file. One thread writes, another collects the files."""

    def __init__(self, paths: Sequence[Path], lengths: Sequence[int], rate_hz: int, unit: int):
        super().__init__()
        self.paths, self.rate_hz, self.unit = tuple(paths), rate_hz, unit
        self.ends = tuple(accumulate(lengths))
        self.pace: Pace | None = None  # None: this source cannot lose samples
        self.facts: dict[str, Any] = {}  # what the driver knows at the start, for each Capture
        self._given: list[Capture] = []  # from a worker that writes the files itself
        self._stop = Event()
        self._whole = self._written = self._total = 0
        self._lost = 0
        # Open the first file here: a radio must never start without a place for its samples.
        self._file: IO[bytes] | None = self.paths[0].open("wb")
        self._heard = time.monotonic()
        self._clock = time.time()

    def writable(self) -> bool:
        return True

    def write(self, data: Any) -> int:
        if self._stop.is_set():
            raise Stopped("the stay was ended")
        self._heard = time.monotonic()
        left = memoryview(data)
        while left:
            if self._file is None:
                raise Stopped("every file of the stay is full")
            piece = left[: self.ends[self._whole] * self.unit - self._written]
            self._file.write(piece)
            self._written += len(piece)
            self._total += len(piece)
            left = left[len(piece) :]
            if self._written == self.ends[self._whole] * self.unit:
                self._file.close()
                following = self._whole + 1
                self._file = (
                    self.paths[following].open("wb") if following < len(self.paths) else None
                )
                self._whole = following
        return len(data)

    def close(self) -> None:
        if not self.closed and self._file is not None:
            self._file.close()
        super().close()

    def stop(self) -> None:
        self._stop.set()

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    def relay(self, capture: Capture) -> None:
        """Take the next finished file from a worker process that runs a stay over the same paths."""
        self._given.append(capture)

    def over(self) -> bool:
        """Whether a driver that waits for samples should give up."""
        return self._stop.is_set() or time.monotonic() - self._heard > QUIET_S

    def _ready(self, number: int, job: Future[Any]) -> bool:
        if number < len(self._given):
            # The worker has judged it. Wait for the last reply: it says that reception ended well.
            return number + 1 < len(self.paths) or (job.done() and job.exception() is None)
        if self._whole <= number:
            return False
        if job.done() and job.exception() is None:
            return True
        # A driver can report a loss after the samples it concerns. Until it has finished without an
        # error, only samples well past the end show that a file is good, and the last has none.
        kept = self.pace.kept if self.pace else self._total // self.unit
        return kept >= self.ends[number] + round(LOOK_S * self.rate_hz)

    def captures(self, job: Future[Any]) -> Iterator[Capture]:
        """Each file as soon as it is whole and its losses are known, in order."""
        for number in range(len(self.paths)):
            while not self._ready(number, job):
                if job.done():
                    job.result()  # the driver says what went wrong
                    raise SourceError("the radio stopped before the end of the recording")
                wait([job], timeout=0.05)
            yield self._capture(number)

    def _capture(self, number: int) -> Capture:
        if number < len(self._given):
            return self._given[number]
        begin, end = (self.ends[number - 1] if number else 0), self.ends[number]
        dropped, gaps = self.pace.between(begin, end) if self.pace else (0, ())
        if gaps and dropped is None:
            dropped = sum(count for _, count in gaps)
        began = self.pace.started if self.pace and self.pace.started else self._clock
        offset = begin + self._lost
        self._lost += max(dropped or 0, sum(count for _, count in gaps))
        facts = dict(self.facts)
        if facts.get("global_index") is not None:
            facts["global_index"] += offset
        return Capture(
            end - begin,
            dropped,
            datetime.fromtimestamp(began + offset / self.rate_hz, UTC),
            (end - begin) / self.rate_hz,
            gaps,
            **facts,
        )
