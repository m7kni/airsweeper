"""Measure repeated headers in high-index binary FSK.

There is no assumed standard, sync value or radio channel. The modulation
hypothesis is one turn of relative phase per symbol. The two narrow lines
then give both the carrier and the clock, even for a fractional sample rate.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Literal

import numpy as np
from numpy.typing import NDArray
from scipy import ndimage

from airsweeper.channel import Channel, percentile
from airsweeper.detectors.base import Context
from airsweeper.framing import burst_edges, coherent_2fsk
from airsweeper.model import Candidate, Certainty, Evidence, Fact
from airsweeper.packet_rules import FskRule, fsk

RULE, WIDTHS = fsk("repeated-fsk-header")
type IQ = NDArray[np.complex64]


def _header(x: IQ, fs: int, edge: int, rule: FskRule) -> NDArray | None:
    # Fit each line independently. A two-tone interferer must also pass the
    # alternating preamble, non-periodic header and repeat tests below.
    size = 1 << (8 * len(x) - 1).bit_length()
    spectrum = abs(np.fft.fft(x, size))
    baud = min(rule.rates)
    lo, hi = round(0.05 * baud * size / fs), round(0.95 * baud * size / fs)
    peaks = np.array([spectrum[-hi:-lo].argmax() - hi, spectrum[lo:hi].argmax() + lo])
    freq = peaks * fs / size
    rate = freq[1] - freq[0]
    if not baud * (1 - rule.tolerance) <= rate <= max(rule.rates) * (1 + rule.tolerance):
        return None
    if min(spectrum[peaks]) ** 2 < 0.025 * len(x) * np.vdot(x, x).real:
        return None
    integral = np.r_[0, np.cumsum(coherent_2fsk(x, fs, freq))]
    step = fs / rate
    # Integrate at quarter-symbol phases near the estimated rising edge.
    starts = edge + np.arange(-48, 145) * step / 4
    edges = starts[:, None] + np.arange(rule.preamble + rule.octets * 8 + 1) * step
    symbols = np.diff(np.interp(edges, np.arange(len(integral)), integral))
    pre = symbols[:, : rule.preamble]
    score = pre[:, 1::2].sum(1) - pre[:, ::2].sum(1)
    best = abs(score).argmax()
    row = symbols[best] * np.sign(score[best]) > 0
    alternating = np.tile([False, True], rule.preamble // 2)
    if np.count_nonzero(row[: rule.preamble] != alternating) > 2:
        return None
    word = row[rule.preamble :]
    half = word.size // 2
    if not 8 <= word.sum() <= word.size - 8 or np.count_nonzero(word[:half] != word[half:]) < 5:
        return None
    return word


def _headers(x: IQ, fs: int, rule: FskRule) -> Iterator[NDArray]:
    if fs < 200_000 or x.size < 0.005 * fs:
        return
    power = ndimage.uniform_filter1d(abs(x) ** 2, round(fs * 0.0001))
    floor = percentile(power, 15)
    # Use a rolling power estimate so that a strong burst cannot hide the next one.
    peak = ndimage.maximum_filter1d(power, round(fs * 0.019))
    mask = power > np.maximum(floor * 1.9, floor + 0.23 * (peak - floor))
    active = ndimage.maximum_filter1d(mask, round(fs * 0.00025))
    for a, b in burst_edges(active):
        if not 0.0048 * fs <= b - a <= 0.010 * fs:
            continue
        start = max(0, a - round(0.00018 * fs))
        word = _header(x[start:b], fs, a - start + round(0.000125 * fs), rule)
        if word is not None:
            yield word


def repeats(pieces: Iterator[IQ], fs: int, rule: FskRule) -> Iterator[bool]:
    """Mark each private header that agrees with one of its sixteen predecessors."""
    previous: list[NDArray] = []
    for piece in pieces:
        for word in _headers(piece, fs, rule):
            yield any(np.count_nonzero(word != old) <= rule.repeat_errors for old in previous)
            previous.append(word)
            if len(previous) > 16:
                previous.pop(0)


class FastPair:
    name = "fast-pair"
    version = 2
    types = ("repeated-fsk-header",)
    scope: Literal["channel"] = "channel"
    needs = ()
    facts: Mapping[str, Fact] = {}

    def wants(self, candidate: Candidate) -> bool:
        low, high = WIDTHS
        return low <= candidate.width_hz <= high and candidate.on_air_s >= 0.009

    def examine(self, subject: Channel, context: Context) -> Iterator[Evidence]:
        if any(repeats((subject.iq[piece] for piece in subject.pieces), subject.rate_hz, RULE)):
            yield Evidence(self.types[0], Certainty.MEASURED, 0.8, {})


DETECTORS = (FastPair(),)
