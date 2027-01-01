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
        self.total = len(self.starts)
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


def bandwidth(meta: Meta) -> int:
    """Keep all usable spectrum, in whole kHz for the broadcast raster readers."""
    return min(meta.rate_hz, meta.usable_hz or meta.rate_hz) // 1000 * 1000


def in_tuning(cells: list[dict], tune: Tuning) -> list[dict]:
    """Associate a cell by its LTE carrier or NR SSB frequency, not its occupied width."""
    return [cell for cell in cells if 2 * abs(cell["frequency_hz"] - tune.centre) <= tune.width]


def search(samples: IQ, meta: Meta, tune: Tuning | None, decoder: str) -> list[dict]:
    """Keep the recording centre and enough spectrum for control and transport."""
    width = bandwidth(meta)
    if width < MIN_WIDTH[decoder] or samples.size < meta.rate_hz // 25:
        return []
    if width != meta.rate_hz:
        samples = resample(samples, round(samples.size * width / meta.rate_hz))
    if decoder == "metadata-lte":
        from airsweeper.station_search import lte_cells as cells
    else:
        from airsweeper.nr_sib import nr_cells as cells

    found = list(cells(samples, width, meta.centre_hz))
    return in_tuning(found, tune) if tune is not None else found
