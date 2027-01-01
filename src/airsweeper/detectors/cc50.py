"""Coherent 50 kbaud FSK with the TI CC1101 variable length packet format.

The CC1101 data sheet describes the repeated sync, whitening and packet CRC.
No specific sync value or product is assumed. Even before the two spectral
line tests, 21 transitions out of 23, repeated 16 bits and CRC-16 give
at most 277 / 2**55 per random start. Limit the number of trials per cut.
"""

from __future__ import annotations

import tomllib
from collections.abc import Iterator, Mapping
from importlib.resources import files
from typing import Literal

import numpy as np
from numpy.typing import NDArray
from scipy import fft, ndimage, signal

from airsweeper.channel import Channel, percentile
from airsweeper.detectors.base import Context
from airsweeper.detectors.srd import CCFraming, _cc_fast, _Frame
from airsweeper.framing import coherent_2fsk
from airsweeper.model import Candidate, Certainty, Evidence, Fact

_RULE = tomllib.loads(
    files("airsweeper").joinpath("data/packets/cc-50000.toml").read_text(encoding="utf-8")
)
FRAMING = CCFraming.compile(_RULE["framing"])
RATE = _RULE["baud"]
SPACING_TOLERANCE_HZ = _RULE["spacing_tolerance_hz"]
MIN_RATE_HZ = _RULE["min_rate_hz"]
MIN_WIDTH_HZ, MAX_WIDTH_HZ = _RULE["widths_hz"]
MIN_SECONDS = _RULE["min_seconds"]
MAX_SECONDS = _RULE["max_seconds"]


def _offset_peaks(p: NDArray, fs: int, height: float) -> NDArray | None:
    # Allow the pair to shift together, but keep the candidate centre between
    # the tones. Pair actual peaks and give only the strongest pair a CRC trial.
    edge = round(len(p) * RATE / fs)
    bins = np.arange(-edge, edge + 1)
    peaks = bins[signal.find_peaks(p[bins], height=height)[0]]
    low, high = peaks[peaks < 0], peaks[peaks > 0]
    spacing = (high - low[:, None]) * fs / len(p)
    i, j = np.nonzero(abs(spacing - RATE) <= SPACING_TOLERANCE_HZ)
    if not i.size:
        return None
    pairs = np.array([low[i], high[j]])
    return pairs[:, p[pairs].min(axis=0).argmax()]


def _packets(x: NDArray, fs: int, *, offset_tolerant: bool = False) -> Iterator[_Frame]:
    size = fft.next_fast_len(8 * len(x))
    p = abs(fft.fft(x, size))
    min_power = 0.025 * len(x) * np.vdot(x, x).real
    if offset_tolerant:
        peaks = _offset_peaks(p, fs, np.sqrt(min_power))
        if peaks is None:
            return
    else:
        # Tuned packet readers still look only around the requested centre.
        centre = round(size * RATE / (2 * fs))
        radius = centre // 3
        peaks = np.array(
            [j - radius + p[j - radius : j + radius].argmax() for j in (-centre, centre)]
        )
    freq = peaks * fs / size
    if abs(freq[1] - freq[0] - RATE) > SPACING_TOLERANCE_HZ or min(p[peaks]) ** 2 < min_power:
        return
    # At modulation index one both tones return to the same relative
    # phase at each boundary. Project onto both and integrate over a symbol.
    n = np.arange(len(x))
    track = coherent_2fsk(x, fs, freq)
    step = fs / RATE
    ticks = np.arange(0, len(x) - step, step)[None, :] + np.arange(12)[:, None] * step / 12
    soft = np.diff(np.interp(ticks, n, track.cumsum()), axis=1)
    power = np.diff(np.interp(ticks, n, (abs(x) ** 2).cumsum()), axis=1)
    for j in np.argsort(-np.mean(abs(soft), axis=1))[:3]:
        frames = [f for f in _cc_fast(soft[j], power[j], FRAMING) if f.checked]
        if frames:
            yield from frames
            return


def _ranges(x, fs):
    power = ndimage.uniform_filter1d(abs(x) ** 2, round(0.0001 * fs))
    peak = ndimage.maximum_filter1d(power, round(0.012 * fs))
    mask = power > np.maximum(0.32 * peak, 2 * percentile(power, 10))
    on = ndimage.maximum_filter1d(mask, round(0.00022 * fs))
    for a, b in np.flatnonzero(np.diff(np.r_[False, on, False])).reshape(-1, 2):
        if not MIN_SECONDS * fs < b - a < MAX_SECONDS * fs:
            continue
        yield a, b


class Cc50:
    name = "cc50"
    version = 2
    types = ("cc-50000",)
    scope: Literal["channel"] = "channel"
    needs = ()
    # At most one candidate per symbol in 32 ranges shorter than 45 ms.
    facts: Mapping[str, Fact] = {
        "frames": Fact(unit="frames", low=1, high=32 * 2250),
        "sync_word": Fact("", 0, 0xFFFF),
    }

    def wants(self, candidate: Candidate) -> bool:
        return (
            MIN_WIDTH_HZ <= candidate.width_hz <= MAX_WIDTH_HZ and candidate.on_air_s >= MIN_SECONDS
        )

    def examine(self, subject: Channel, context: Context) -> Iterator[Evidence]:
        fs = subject.rate_hz
        if fs < MIN_RATE_HZ:
            return
        checked = tried = 0
        sync_word = None
        for piece in subject.pieces:
            x = subject.iq[piece]
            if len(x) < MIN_SECONDS * fs:
                continue
            for a, b in _ranges(x, fs):
                tried += 1
                for frame in _packets(x[a:b], fs, offset_tolerant=True):
                    checked += 1
                    if sync_word is None:
                        sync_word = frame.sync_word
                if tried >= 32:
                    break
            if tried >= 32:
                break
        if checked:
            facts = {"frames": checked}
            if sync_word is not None:
                facts["sync_word"] = sync_word
            yield Evidence("cc-50000", Certainty.DECODED, 0.95, facts)


DETECTORS = (Cc50(),)
