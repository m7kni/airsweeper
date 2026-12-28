"""HFDL timing, ICAO Annex 10, Volume III, Part I, Chapter 11 and ARINC 635.

Look for the 1,800 Bd clock and common training in two adjacent slots
(13 per 32 s frame). Measure only: neither the training bits nor any data
are read. The windows and thresholds below are receiver choices.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Literal

import numpy as np
from numpy.typing import NDArray
from scipy import ndimage, signal

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.model import Candidate, Certainty, Evidence, Fact

type IQ = NDArray[np.complex64]
_SLOT = 32 / 13
_BAUD = 1800


def _starts(channel: Channel) -> Iterator[tuple[float, IQ]]:
    """Keep recording time across gaps and never measure across a join."""
    rate = channel.rate_hz
    block = round(rate * 0.005)
    for span, piece in zip(channel.times, channel.pieces, strict=True):
        x = channel.iq[piece]
        if x.size < rate:
            continue
        power = (abs(x[: x.size // block * block].reshape(-1, block)) ** 2).mean(axis=1)
        floor = max(channel.noise_power * 2, 0.12 * float(np.percentile(power, 90)))
        on = ndimage.maximum_filter1d(power > floor, 5)
        edges = np.flatnonzero(np.diff(on, prepend=False, append=False)).reshape(-1, 2)
        for a, b in edges:
            if (b - a) * block < rate:
                continue
            start = int(a) * block
            yield span.start + start / rate, x[start : start + rate]


def _training(x: IQ, rate: int) -> IQ | None:
    # A second of squared envelope gives 1 Hz bins. Demand a symbol line
    # relative to both total power and nearby bins, independently on each burst.
    spectrum = abs(np.fft.rfft(abs(x) ** 2))
    peak = spectrum[_BAUD - 1 : _BAUD + 2].max()
    if peak <= max(0.045 * spectrum[0], 5 * np.median(spectrum[_BAUD - 80 : _BAUD + 81])):
        return None
    # Compare changes over one symbol, not absolute phase: two transmitters
    # can have different carrier offsets. Ignore a steady keying tone.
    head = signal.resample_poly(x[round(0.09 * rate) : round(0.21 * rate)], 4 * _BAUD, rate)
    steps = head[4:] * head[:-4].conj()
    steps -= steps.mean()
    norm = np.linalg.norm(steps)
    if norm < 0.3 * np.linalg.norm(abs(head) ** 2) or not norm:
        return None
    return (steps / norm).astype(np.complex64)


class Hfdl:
    name = "hfdl"
    version = 1
    scope: Literal["channel"] = "channel"
    types = ("hfdl",)
    needs = ()
    facts: Mapping[str, Fact] = {"slot_ms": Fact("ms", 2440, 2480)}

    def wants(self, candidate: Candidate) -> bool:
        return 1400 <= candidate.width_hz <= 7000 and candidate.on_air_s >= 2

    def examine(self, subject: Channel, context: Context) -> Iterator[Evidence]:
        if subject.rate_hz < 4800 or subject.seconds < 2:
            return
        previous: tuple[float, IQ] | None = None
        for at, burst in _starts(subject):
            training = _training(burst, subject.rate_hz)
            if training is None:
                continue
            if previous is not None and abs(at - previous[0] - _SLOT) < 0.015:
                # Allow for the 5 ms power bins and differing key-up ramps.
                corr = signal.correlate(training, previous[1], mode="same")
                mid = len(corr) // 2
                if abs(corr[mid - 108 : mid + 109]).max() > 0.6:
                    yield Evidence(
                        "hfdl",
                        Certainty.MEASURED,
                        0.8,
                        {"slot_ms": round(1000 * (at - previous[0]))},
                    )
                    return
            previous = at, training


DETECTORS = (Hfdl(),)
