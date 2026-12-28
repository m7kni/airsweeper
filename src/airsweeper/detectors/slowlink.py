"""Slow vehicle tracking format, not evidence of a particular sender or event.

WO1997045962A1, paragraphs 41 and 57 (Figure 5): VHF FSK, 55.8 Bd,
2.5 kHz deviation and two dotting/flag/null markers around a 63-bit word.
The 17.92 ms clock, upper tone as one, extra edge symbol and BCH generator
are properties of the variant checked here, not claims about the patent.

Under independent fair noise decisions, each fixed trial needs 32 marker
bits and 24 check bits. Count even rejected timings: at most 18,000 starts
in 20 s per channel, 41 marker separations, two alignments, 6,000 survey
candidates. The union bound is 18000 * 41 * 2 * 6000 / 2**56 < 1.3e-7
per recording. Overlapping trials need not be independent.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Literal

import numpy as np
from numpy.typing import NDArray

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.detectors.fourfsk import wants_narrow
from airsweeper.model import Candidate, Certainty, Evidence, Fact

SYMBOL_MS = 17.92
TICKS = 16
FLAG = np.array([-1 if bit == "0" else 1 for bit in "0101100011010000"])


def _checked(word: int) -> bool:
    # BCH(63,39), exact division only. Never correct or interpret the word.
    while word.bit_length() > 24:
        word ^= 0x1DB2777 << (word.bit_length() - 25)
    return word == 0


def _markers(tones: NDArray[np.float64]) -> list[int]:
    windows = np.lib.stride_tricks.sliding_window_view(tones, 15 * TICKS + 1)[:, ::TICKS]
    signed = windows * FLAG
    exact = np.flatnonzero(signed.min(axis=1) > 800)
    if not exact.size:
        return []
    # A marker matches at several adjacent phases. Pick the strongest
    # correlation before looking at any check bits.
    peaks = []
    for group in np.split(exact, np.flatnonzero(np.diff(exact) > 1) + 1):
        score = signed[group].sum(axis=1)
        peaks.append(int(group[score.argmax()]))
    return peaks


def _period(steps: NDArray[np.float32], rate: int) -> float | None:
    # Leave margins at both edges for clock drift across a marker.
    tick = rate * SYMBOL_MS / (1000 * TICKS)
    edges = np.rint(np.arange(0, steps.size - 1, tick)).astype(int)
    total = np.cumsum(steps, dtype=np.float64)
    tones = (total[edges[12:]] - total[edges[:-12]]) / (edges[12:] - edges[:-12])
    markers = _markers(tones)
    for start in markers:
        for end in markers:
            gap = end - start
            if abs(gap - 80 * TICKS) > 20:
                continue
            # The markers are 80 symbols apart, irrespective of the time
            # the carrier stays up after the last flag.
            middle = tones[start + np.rint(np.arange(16, 80) * gap / 80).astype(int)]
            if np.any(np.abs(middle) < 800):
                continue
            bits = int.from_bytes(np.packbits(middle > 0).tobytes(), "big")
            if _checked(bits >> 1) or _checked(bits & ((1 << 63) - 1)):
                return gap * SYMBOL_MS / (80 * TICKS)
    return None


class SlowLink:
    name = "slowlink"
    version = 1
    scope: Literal["channel"] = "channel"
    types = ("slowlink",)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {"symbol_ms": Fact("ms", 17, 19), "checked": Fact(flag=True)}

    def wants(self, candidate: Candidate) -> bool:
        return wants_narrow(candidate) and candidate.on_air_s >= 1.6

    def examine(self, subject: Channel, context: Context) -> Iterator[Evidence]:
        if subject.rate_hz < 12_000:
            return
        for piece in subject.pieces:
            if piece.stop - piece.start < subject.rate_hz * 1.68:
                continue
            period = _period(subject.phase_step_hz[piece.start : piece.stop - 1], subject.rate_hz)
            if period is not None:
                yield Evidence(
                    "slowlink",
                    Certainty.DECODED,
                    1.0,
                    {"symbol_ms": round(period, 3), "checked": True},
                )
                return


DETECTORS = (SlowLink(),)
