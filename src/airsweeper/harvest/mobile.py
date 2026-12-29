"""Read public downlink broadcasts from three short parts of a declared mobile band."""

from __future__ import annotations

from collections import deque

import numpy as np
from scipy.signal import resample

from airsweeper.sigmf import Meta

from .stream import IQ, Tuning

MIN_WIDTH = {"metadata-lte": 1_920_000, "metadata-nr": 3_600_000}


class Probes:
    """Use the original stream, before channel filter overlap can cross a probe boundary."""

    def __init__(self, samples: int, rate: int):
        size = min(samples, rate * 2 // 5)
        last = samples - size
        self.starts = deque(sorted({0, last // 2, last}))
        self.buffer = np.empty(size, np.complex64)
        self.offset = 0

    def feed(self, block: IQ):
        """Yield a borrowed window. Short recordings can have overlapping probes."""
        first = self.offset
        self.offset += block.size
        while self.starts and self.starts[0] < self.offset:
            start = self.starts[0]
            end = start + self.buffer.size
            lo, hi = max(first, start), min(end, self.offset)
            self.buffer[lo - start : hi - start] = block[lo - first : hi - first]
            if self.offset < end:
                return
            yield start, self.buffer
            self.starts.popleft()
            if self.starts and self.starts[0] < end:
                overlap = end - self.starts[0]
                self.buffer[:overlap] = self.buffer[-overlap:]


def search(samples: IQ, meta: Meta, tune: Tuning, decoder: str) -> list[dict]:
    """Limit the raster and the control channel to the requested spectrum."""
    rate = meta.rate_hz
    width = tune.width // 1000 * 1000
    if width < MIN_WIDTH[decoder] or samples.size < rate // 25:
        return []
    if width != rate:
        # Use whole milliseconds so that resampling preserves the raster.
        ms = samples.size // (rate // 1000)
        samples = samples[: ms * (rate // 1000)]
        offset = tune.centre - meta.centre_hz
        if offset:
            # Bound the oscillator scratch space even at the highest input rate.
            shifted = np.empty_like(samples)
            step = -2j * np.pi * offset / rate
            for begin in range(0, samples.size, 65536):
                end = min(begin + 65536, samples.size)
                shifted[begin:end] = samples[begin:end] * np.exp(step * np.arange(begin, end))
            samples = shifted
        samples = resample(samples, ms * (width // 1000))
    if decoder == "metadata-lte":
        from airsweeper.station_search import lte_cells

        return list(lte_cells(samples, width, tune.centre))
    from airsweeper.nr_sib import nr_cells

    return list(nr_cells(samples, width, tune.centre))
