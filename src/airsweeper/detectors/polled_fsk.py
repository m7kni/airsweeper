"""Measure the calls of a polled two-way FSK link that has no published standard.

Every number here was measured. A call is binary FSK at 20 kbaud with tones about 11 kHz either
side of the carrier. Its symbols are Manchester pairs: 16 equal bits, one opposite bit and 113 more.
Frame bits 33 to 96 are a data field, which stays blank in most calls. The product is unknown.

The calls have no checksum that has been found, so the name is never more than measured. It takes
two equal calls with a blank field. Random symbols form the pairs of one call with a chance of
2**-130 at each place and clock tried. Random Manchester data leaves the field blank once in 2**64.
The clock and duration limits, power gates and deviation limits are detector choices.

The header is compared within one recording only. No header, data or reply enters the result.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Literal

import numpy as np
from numpy.typing import NDArray
from scipy import ndimage, signal

from airsweeper.channel import Channel, percentile
from airsweeper.detectors.base import Context
from airsweeper.model import Candidate, Certainty, Evidence, Fact

BAUD = 20_000
PREAMBLE = 16
FRAME = 114
FIELD = slice(33, 97)
SECONDS = 2 * (PREAMBLE + FRAME) / BAUD  # of one call, two symbols to a bit
_RATE = 200_000
_MINIMUM_RATE_HZ = 50_000
_CLOCKS = BAUD * (1 + np.arange(-3, 4) * 0.0008)

type IQ = NDArray[np.complex64]
type Bits = NDArray[np.bool_]


def _frame(symbols: Bits) -> Bits | None:
    """The bits after the preamble, with the preamble's bit as zero."""
    for phase in (0, 1):
        pairs = symbols[phase : phase + (symbols.size - phase) // 2 * 2].reshape(-1, 2)
        valid = pairs[:, 0] != pairs[:, 1]
        for a, b in np.flatnonzero(np.diff(valid, prepend=False, append=False)).reshape(-1, 2):
            bits = pairs[a:b, 0]
            if bits.size < PREAMBLE + FRAME:
                continue
            # A pair or two of noise can fit on either side. A longer run is another layout.
            spare = bits.size - PREAMBLE - FRAME
            for start in range(max(0, spare - 2), min(spare, 2) + 1):
                word = bits[start : start + PREAMBLE + FRAME] ^ bits[start]
                if not word[:PREAMBLE].any() and word[PREAMBLE]:
                    return word[PREAMBLE:]
    return None


def _call(x: IQ) -> Bits | None:
    step = np.angle(x[1:] * x[:-1].conj()) * (_RATE / (2 * np.pi))
    low, high = np.percentile(ndimage.uniform_filter1d(step, 6)[200:-200], [10, 90])
    if not 7_000 <= (high - low) / 2 <= 15_000:
        return None
    n = np.arange(x.size)
    power = [
        abs(ndimage.uniform_filter1d(x * np.exp(-2j * np.pi * hz / _RATE * n), _RATE // BAUD))
        for hz in (low, high)
    ]
    track = power[1] - power[0]
    for baud in _CLOCKS:
        size = _RATE / baud
        for phase in np.arange(8) / 8:
            at = np.arange(phase * size, x.size - 1, size).round().astype(int)
            word = _frame(track[at] > 0)
            if word is not None:
                return word
    return None


def calls(x: IQ, rate: int) -> Iterator[tuple[float, Bits]]:
    """The start in seconds and the frame bits of every call."""
    if rate < _MINIMUM_RATE_HZ or x.size < 0.014 * rate:
        return
    power = ndimage.uniform_filter1d(abs(x) ** 2, max(4, round(rate * 0.0004)))
    # A louder neighbour must not hide the next call, so take the peak near each sample only.
    peak = ndimage.maximum_filter1d(power, round(rate * 0.03))
    floor = max(float(percentile(power, 15)), 1e-9 * float(peak.max()))
    active = power > np.maximum(2 * floor, floor + 0.2 * (peak - floor))
    active = ndimage.maximum_filter1d(active, round(rate * 0.0004))
    pad = round(rate * 0.0004)
    for a, b in np.flatnonzero(np.diff(active, prepend=False, append=False)).reshape(-1, 2):
        if not 0.0125 * rate <= b - a <= 0.0165 * rate:
            continue
        start = max(0, a - pad)
        part = x[start : b + pad]
        if rate != _RATE:
            part = signal.resample_poly(part, _RATE, rate)
        word = _call(part)
        if word is not None:
            yield float(a / rate), word


class PolledFsk:
    name = "polled-fsk"
    minimum_rate_hz = _MINIMUM_RATE_HZ
    version = 1
    types = ("polled-fsk-20k",)
    scope: Literal["channel"] = "channel"
    needs = ()
    facts: Mapping[str, Fact] = {}

    def wants(self, candidate: Candidate) -> bool:
        return 12_000 <= candidate.width_hz <= 100_000 and candidate.on_air_s >= 0.02

    def examine(self, subject: Channel, context: Context) -> Iterator[Evidence]:
        blank: set[bytes] = set()
        for piece in subject.pieces:
            for _, word in calls(subject.iq[piece], subject.rate_hz):
                if word[FIELD].any():
                    continue
                if word.tobytes() in blank:
                    yield Evidence(self.types[0], Certainty.MEASURED, 0.8, {})
                    return
                blank.add(word.tobytes())


DETECTORS = (PolledFsk(),)
