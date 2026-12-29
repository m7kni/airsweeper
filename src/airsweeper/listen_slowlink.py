"""Tracker uplink, WO1997045962A1 Figure 5. The extra cell and BCH
generator are observed properties. The information layout is unknown.

For independent fair noise decisions, count every timing, even rejected ones.
Two markers need 32 bits plus 24 BCH bits. With just one marker, use the
nominal clock and require both disjoint halves of every word cell to agree.
Under the same model for half cells that adds 63 constraints to 16 + 24.
In 20 s over 6000 survey candidates, 18000 starts, two polarities and two
alignments, the union bound is 6000 * 18000 * 4 * (41 / 2**56 + 2 / 2**103)
< 2.5e-7. Trials can overlap. This does not model structured interference.
Even one-bit correction multiplies the paired bound by 64, so use exact
division only.
"""

from __future__ import annotations

from collections.abc import Iterator

import numpy as np
from numpy.typing import NDArray

NAME = "slowlink"
VERSION = 1
MODES = (NAME,)
SYMBOL_MS = 17.92
TICKS = 16
FLAG = np.array([-1 if bit == "0" else 1 for bit in "0101100011010000"])


def _checked(word: int) -> bool:
    while word.bit_length() > 24:
        word ^= 0x1DB2777 << (word.bit_length() - 25)
    return word == 0


def _markers(tones: NDArray[np.float64]) -> list[int]:
    windows = np.lib.stride_tricks.sliding_window_view(tones, 15 * TICKS + 1)[:, ::TICKS]
    signed = windows * FLAG
    exact = np.flatnonzero(signed.min(axis=1) > 800)
    if not exact.size:
        return []
    peaks = []
    for group in np.split(exact, np.flatnonzero(np.diff(exact) > 1) + 1):
        score = signed[group].sum(axis=1)
        peaks.append(int(group[score.argmax()]))
    return peaks


def _timings(markers: list[int]) -> Iterator[tuple[int, int, bool]]:
    nominal = 80 * TICKS
    for start in markers:
        for end in markers:
            gap = end - start
            if gap > nominal + 20:
                break
            if abs(gap - nominal) <= 20:
                yield start, gap, True
        yield start, nominal, False
        yield start - nominal, nominal, False


def frames(steps: NDArray[np.float32], rate: int) -> Iterator[tuple[float, float, dict]]:
    """Yield first symbol centre, period in ms and all checked alignments."""
    if rate < 12000 or len(steps) < rate * 1.39:
        return
    tick = rate * SYMBOL_MS / (1000 * TICKS)
    edges = np.rint(np.arange(0, steps.size - 1, tick)).astype(int)
    total = np.cumsum(steps, dtype=np.float64)[edges]
    tones = (total[12:] - total[:-12]) / (edges[12:] - edges[:-12])
    halves = (total[6:] - total[:-6]) / (edges[6:] - edges[:-6])
    hits = []
    for polarity in (1, -1):
        for start, gap, paired in _timings(_markers(tones * polarity)):
            cells = start + np.rint(np.arange(16, 80) * gap / 80).astype(int)
            if cells[1] < 0 or cells[-2] >= len(tones):
                continue
            available = (cells >= 0) & (cells < len(tones))
            cells = cells.clip(0, len(tones) - 1)
            middle = tones[cells] * polarity
            valid = available & (np.abs(middle) > 800)
            if not paired:
                valid &= (halves[cells] > 0) == (halves[cells + 6] > 0)
            words = {}
            for offset in (0, 1):
                window = slice(offset, offset + 63)
                if not valid[window].all():
                    continue
                bits = int.from_bytes(np.packbits(middle[window] > 0).tobytes(), "big") >> 1
                if _checked(bits):
                    words[str(16 + offset)] = f"{bits:063b}"
            if words:
                hits.append((start, paired, gap, words))
    # The paired timing takes precedence over the two single-marker views.
    hits.sort(key=lambda hit: hit[0])
    index = 0
    while index < len(hits):
        first = index
        while index < len(hits) and hits[index][0] - hits[first][0] <= 2 * TICKS:
            index += 1
        start, _, gap, words = max(hits[first:index], key=lambda hit: (hit[1], len(hit[3])))
        yield (
            max(0, start + 6) * tick / rate,
            gap * SYMBOL_MS / (80 * TICKS),
            {
                "words_by_start_bit": words,
                "ambiguous": len(words) > 1,
            },
        )


def read(iq, rate, mode):
    """Read complete checked words in wire order. Bit offsets start at zero."""
    if mode != NAME or rate < 12000:
        raise ValueError("expected slowlink at 12 kS/s or more")
    steps = np.angle(iq[1:] * iq[:-1].conj()) * (rate / (2 * np.pi))
    for at, _, item in frames(steps, rate):
        yield at, "BCH(63,39)", item
