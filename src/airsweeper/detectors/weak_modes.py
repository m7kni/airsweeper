"""FT4 (QEX 2020), JS8 normal (JS8Call js8a_params and genjs8), FreeDV RADE V2
(rade_c rade_v2_ofdm.h). Timing and modulation only, never message or voice content.
"""

from collections.abc import Iterable, Mapping
from typing import Literal

import numpy as np
from scipy import fft

from airsweeper.channel import Channel
from airsweeper.detectors.amateur import Ft8, _extent, _reach, _transform
from airsweeper.detectors.base import Context
from airsweeper.detectors.ofdm import find_prefix, product
from airsweeper.model import Candidate, Certainty, Evidence, Fact, score_db


class Js8(Ft8):
    """Normal speed JS8 shares FT8 timing but not its seven sync tones."""

    name = "js8"
    types = ("js8",)
    sync = (4, 2, 5, 6, 1, 3, 0)


class Ft4:
    name = "ft4"
    version = 1
    scope: Literal["channel"] = "channel"
    types = ("ft4",)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {}

    def wants(self, candidate: Candidate) -> bool:
        return candidate.width_hz <= 6500 and _extent(candidate) >= 3.0

    def examine(self, subject: Channel, context: Context) -> Iterable[Evidence]:
        spectrum = _transform(subject.iq, subject.rate_hz, 10, subject.pieces)
        if spectrum is None or spectrum.seconds < 5:
            return
        # 48 ms symbols. Search in quarter symbols and half-tone bins.
        base = spectrum.cut(0, min(2 * _reach(subject.candidate), 6000), 8000)
        frames = np.lib.stride_tricks.sliding_window_view(base, 384)[::96]
        power = np.abs(fft.fft(frames * np.hanning(384).astype(np.float32) ** 0.5, 768)) ** 2
        power = fft.fftshift(power, axes=1)
        rows = len(power) - 4 * 102
        hits = np.zeros((rows, 762), np.int16)
        contrast = np.zeros_like(hits, dtype=np.float32)
        markers = ((0, 1, 3, 2), (1, 0, 2, 3), (2, 3, 1, 0), (3, 2, 0, 1))
        for block, pattern in enumerate(markers):
            for symbol, tone in enumerate(pattern):
                first = 4 * (33 * block + symbol)
                bins = power[first : first + rows]
                choices = [bins[:, i : i + 762] for i in (0, 2, 4, 6)]
                right = choices[tone] > np.maximum.reduce(
                    [p for i, p in enumerate(choices) if i != tone]
                )
                hits += right
                others = sum(p for i, p in enumerate(choices) if i != tone)
                contrast += np.log10((3 * choices[tone] + 1e-20) / (others + 1e-20))
        best = float(contrast[hits >= 15].max(initial=0)) * 10 / 16
        if best > 7:
            yield Evidence(self.name, Certainty.MEASURED, score_db(best - 7), {"carries": "data"})


class Rade:
    name = "freedv-rade"
    version = 1
    scope: Literal["channel"] = "channel"
    types = ("freedv-rade",)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {}

    def wants(self, candidate: Candidate) -> bool:
        return candidate.width_hz <= 6500 and _extent(candidate) >= 0.8

    def examine(self, subject: Channel, context: Context) -> Iterable[Evidence]:
        spectrum = _transform(subject.iq, subject.rate_hz, 4, subject.pieces)
        if spectrum is None or spectrum.seconds < 1:
            return
        hz, power = spectrum.smooth(875, _reach(subject.candidate))
        samples = spectrum.cut(float(hz[power.argmax()]), 1800, 8000)
        products = product(samples, 128)
        prefix = find_prefix(
            products, float(np.mean(np.abs(samples) ** 2)), 160, [(0, 32)], len(products)
        )
        if prefix.alike < 0.3 or prefix.contrast < 5:
            return
        # Remove the measured carrier offset before counting occupied bins.
        start = prefix.start + 32
        blocks = np.lib.stride_tricks.sliding_window_view(samples[start:], 128)[::160]
        corrected = blocks * np.exp(-1j * prefix.turn * np.arange(128) / 128)
        levels = fft.fftshift(np.mean(np.abs(fft.fft(corrected)) ** 2, axis=0))
        first = int(np.argmax(np.convolve(levels, np.ones(14), "valid")))
        if not 50 <= first <= 64:
            return
        band = levels[first : first + 14]
        guard = np.r_[levels[first - 2 : first], levels[first + 14 : first + 16]]
        if band.min() > 2 * guard.max() and band.min() > 0.15 * band.max():
            yield Evidence(
                self.name,
                Certainty.MEASURED,
                score_db(10 * np.log10(prefix.contrast / 5)),
                {"carries": "voice"},
            )


DETECTORS = (Ft4(), Js8(), Rade())
