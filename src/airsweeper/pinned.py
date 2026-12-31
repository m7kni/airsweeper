"""One pinned session. Every hop carries two audio channels, waterfall and recorder IQ."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from itertools import islice

import numpy as np
from scipy import fft

from airsweeper.live import dsp
from airsweeper.real_iq import RealForward, pack
from airsweeper.sources.base import SourceError
from airsweeper.sources.session import IQChunk, SessionConfig, SourceSession, applied_config
from airsweeper.stream_bank import IQ, Bank, Cut

RATE = 32_000


@dataclass(frozen=True)
class Monitor:
    """One waterfall row (low to high, dBFS) and two signed little-endian PCM blocks."""

    db: list[int]
    pcm: tuple[bytes, bytes]


class Pinned(Iterator[IQChunk]):
    """Own a fresh fixed session, deliver synchronous monitors and yield the third cut.

    There is no queue. The consumer must drain the stream at the source rate.
    A finite chunk limit flushes the final partial hop for an invented run.
    """

    def __init__(
        self,
        source: SourceSession,
        config: SessionConfig,
        frequencies: tuple[int, int, int],
        monitor: Callable[[Monitor], None],
        *,
        limit: int | None = None,
        real_adc: bool = False,
    ) -> None:
        config = applied_config(source, config)
        self.config = replace(config, centre_hz=frequencies[2], rate_hz=RATE)
        self._source = source
        # A real source describes the ADC clock and zero-frequency edge.
        self._tuning = (
            SessionConfig(config.centre_hz - config.rate_hz // 2, 2 * config.rate_hz, config.gain)
            if real_adc
            else config
        )
        self._monitor = monitor
        self._sounds = (dsp.Sound(RATE, 0, "nfm"), dsp.Sound(RATE, 0, "nfm"))
        cuts = [Cut(hz - config.centre_hz, 12_500, RATE) for hz in frequencies]
        self._bank = Bank(config.rate_hz, cuts, forward=self._forward)
        self._real = RealForward(self._bank.size) if real_adc else None
        self._rows = self._bank.stream(self._chunks(limit))
        self._db: list[int] = []
        self._stopped = False
        self.wanted: int | None = None

    def _chunks(self, limit: int | None) -> Iterator[IQ]:
        first = 0
        for index, chunk in enumerate(islice(self._source, limit), 1):
            if chunk.first != first or chunk.config != self._tuning:
                raise SourceError("gap or retune on pinned radio")
            first += chunk.iq.size
            if index == limit:
                self.wanted = round(first * RATE / self._tuning.rate_hz)
            yield pack(chunk.iq.real) if self._real else chunk.iq
        if self.wanted is None:
            raise SourceError("pinned radio stopped giving samples")

    def _forward(self, frame: IQ) -> IQ:
        spectrum = self._real(frame) if self._real else fft.fft(frame)
        # Peak per pixel, including both edges even if the grid is uneven.
        width = min(dsp.BINS, frame.size)
        bins = np.arange(width) * frame.size // width
        peak = np.maximum.reduceat(np.abs(np.fft.fftshift(spectrum)), bins)
        self._db = np.rint(20 * np.log10(peak / frame.size + 1e-8)).astype(int).tolist()
        return spectrum

    def __next__(self) -> IQChunk:
        if self._stopped:
            raise StopIteration
        batch = next(self._rows)
        a, b, narrow = batch.iq
        self._monitor(Monitor(self._db, (self._sounds[0].feed(a), self._sounds[1].feed(b))))
        narrow.flags.writeable = False
        return IQChunk(batch.first, self.config, narrow)

    def retune(self, centre_hz: int) -> None:
        raise SourceError("cannot retune a pinned radio")

    def set_gain(self, gain: float) -> None:
        raise SourceError("cannot change gain on a pinned radio")

    def stop(self) -> None:
        if not self._stopped:
            self._stopped = True
            self._source.stop()
