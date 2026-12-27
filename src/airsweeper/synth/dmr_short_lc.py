"""Synthetic DMR Short LC with the traffic sync erased, ETSI TS 102 361-1 B.2.3."""

from __future__ import annotations

import numpy as np

from airsweeper.synth.base import IQ, Generator
from airsweeper.synth.dmr_data import short_control
from airsweeper.synth.fourfsk import RATE


def without_sync(rng: np.random.Generator, seconds: float, *, damage: str = "") -> IQ:
    """Erase the middle of each traffic burst, preserving all CACH symbols."""
    size = round(seconds * RATE)
    out = np.empty(size, np.complex64)
    for first in range(0, size, 8 * 1440):
        word = (2 << 24) | int(rng.integers(1 << 24))
        frame = short_control(rng, word, damage=damage)
        frame.reshape(-1, 1440)[:, 660:900] = 0
        out[first : first + frame.size] = frame[: size - first]
    return out


GENERATORS = (Generator("dmr-short-lc", RATE, 12_500, (410_000_000, 420_000_000), without_sync),)
