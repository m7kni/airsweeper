"""ETSI EN 300 175-2: classic DECT GFSK and the P00 short physical packet.

Only the fixed part synchronisation field is structured. Random padding stands
in for everything else. There are no identities or messages.
"""

from __future__ import annotations

import numpy as np

from airsweeper.synth.base import IQ, Generator, bits_of, gfsk, random_bits

RATE = 4_608_000


def beacons(
    rng: np.random.Generator,
    seconds: float,
    *,
    sync: int = 0xE98A,
    period: float = 0.010,
    length: int = 96,
) -> IQ:
    out = np.zeros(round(seconds * RATE), np.complex64)
    field = np.r_[np.tile(np.array([1, 0], np.uint8), 8), bits_of(sync, 16)]
    frame = round(period * RATE)
    for start in range(int(rng.integers(frame)), len(out), frame):
        symbols = np.r_[field, random_bits(rng, length - len(field))]
        wave = gfsk(symbols, 4, RATE, 288_000, 0.5)
        out[start : start + wave.size] = wave[: len(out) - start]
    return out


GENERATORS = (
    Generator(
        # Leave room on both sides to distinguish a single carrier from
        # broadband impulses filling the recording.
        "dect",
        RATE,
        1_728_000,
        (1_881_792_000, 1_897_344_000),
        beacons,
        raster_hz=1_728_000,
        min_rate_hz=RATE,
    ),
)
