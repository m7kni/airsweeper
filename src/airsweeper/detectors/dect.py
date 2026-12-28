"""Classic European DECT fixed part timing, ETSI EN 300 175-2 (physical layer).

Carriers F0 to F9, 1.152 Mbaud GFSK, a 10 ms frame and the 96-symbol P00
short packet. Check the envelope first. Compare only the public S field
(alternating preamble and fixed part synchronisation word), never the A field.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Literal

import numpy as np
from numpy.typing import NDArray
from scipy import ndimage

from airsweeper.detectors.base import Context, SliceSubject
from airsweeper.model import Candidate, Certainty, Evidence, Fact, Span

SPACING = 1_728_000
SPS = 4
RATE = SPS * 1_152_000
FRAME = RATE // 100
PACKET = 96 * SPS
SYNC = np.array([1 if bit == "1" else -1 for bit in "10101010101010101110100110001010"])
type IQ = NDArray[np.complex64]


def _sync(x: IQ, edge: int) -> int | None:
    # Try quarter-symbol phases within ten symbols of the power crossing.
    # A phase change over a symbol measures the signed deviation. Remove a
    # small tuning error, but require the swing of GFSK, not just its signs.
    starts = np.arange(edge - 10 * SPS, edge + 10 * SPS + 1)
    starts = starts[(starts >= 0) & (starts + PACKET <= len(x))]
    if not starts.size:
        return None
    at = starts[:, None] + SPS * np.arange(len(SYNC))
    phase = np.angle(x[at + SPS - 1] * x[at].conj())
    bias = phase.mean(axis=1, keepdims=True)
    signed = (phase - bias) * SYNC
    good = (abs(bias[:, 0]) < 0.45) & ((signed > 0).sum(axis=1) >= 30)
    score = np.where(good, signed.mean(axis=1), 0)
    best = score.argmax()
    return int(starts[best]) if 0.55 < score[best] < 1.5 else None


def _train(x: IQ) -> tuple[list[int], float]:
    power = ndimage.uniform_filter1d(abs(x) ** 2, 8 * SPS)
    floor = max(float(np.median(power)), 1e-15)
    # A strong packet rings past its edges after channel filtering. Use a
    # local threshold so the tails do not make it look like a long packet.
    peak = ndimage.maximum_filter1d(power, 2 * PACKET)
    active = power > np.maximum(3 * floor, floor + 0.2 * (peak - floor))
    edges = np.flatnonzero(np.diff(np.r_[False, active, False])).reshape(-1, 2)
    starts: list[int] = []
    for left, right in edges:
        # Allow for the smoothing window at each edge and transmitter ramps.
        if abs(right - left - PACKET) > 16 * SPS:
            continue
        start = _sync(x, left)
        if start is not None:
            starts.append(start)
    # Other time slots may be in use. Require three consecutive frames in
    # the same slot, within two symbols each way for clock error and noise.
    for first in starts:
        train = [first]
        for other in starts:
            gap = other - train[-1] - FRAME
            if gap > 2 * SPS:
                break
            if gap >= -2 * SPS:
                train.append(other)
        if len(train) >= 3:
            level = np.median([power[t + PACKET // 2] for t in train])
            return train, 10 * float(np.log10(max(level / floor - 1, 1e-3)))
    return [], 0.0


class Dect:
    name = "dect"
    version = 1
    scope: Literal["slice"] = "slice"
    types = ("dect",)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {"beacons": Fact(low=3, high=100)}

    def wants(self, candidate: Candidate) -> bool:
        return False  # shorter than a survey time bin and wider than a channel

    def examine(self, subject: SliceSubject, context: Context) -> Iterator[Evidence]:
        survey = subject.survey
        seconds = min(survey.seconds, 1.0)
        if seconds < 0.021:
            return
        for carrier in range(10):
            hz = 1_897_344_000 - carrier * SPACING
            if 2 * abs(hz - survey.centre_hz) + SPACING > survey.usable_hz:
                continue
            # Probe one tenth of a second. Follow a confirmed beacon in
            # bounded blocks, keeping each observed train and its duty apart.
            spans: list[Span] = []
            levels: list[float] = []
            count = 0
            for block in range(10):
                at = block / 10
                length = min(0.1, seconds - at)
                if length < 0.021:
                    break
                train, snr = _train(subject.tune(hz, SPACING, at, length, RATE))
                if not train:
                    if not spans:
                        break
                    continue
                spans.append(Span(at + train[0] / RATE, at + (train[-1] + PACKET) / RATE))
                levels.append(snr)
                count += len(train)
            if not spans:
                continue
            low, high = hz - SPACING // 2, hz + SPACING // 2
            peak = survey.max_db[survey.index(low) : survey.index(high) + 1].max()
            target = Candidate(
                -1,
                low,
                high,
                hz,
                float(np.median(levels)),
                float(peak),
                count * PACKET / RATE / seconds,
                tuple(spans),
            )
            yield Evidence("dect", Certainty.MEASURED, 0.8, {"beacons": count}, target)


DETECTORS = (Dect(),)
