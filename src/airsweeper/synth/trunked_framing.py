"""Invented FSK recordings with clear sync markers and random filler, no traffic.

TETRAPOL PAS 0001-2 gives the seven-bit sync and 20 ms at 8,000 symbols/s.
ProVoice's two full-length words are from DSD-FME's `dsd.h`; the fixture makes
no claim about the rest of a traffic frame.
"""

from __future__ import annotations

import numpy as np

from airsweeper.synth.base import IQ, Generator, gfsk, random_bits


def tetrapol(
    rng: np.random.Generator, seconds: float, *, interval: int = 160, damaged: bool = False
) -> IQ:
    bits = random_bits(rng, round(seconds * 8_000))
    sync = [1, 0, 1, 0, 0, 1, 1] if not damaged else [1, 0, 1, 1, 0, 1, 1]
    for start in range(29, bits.size - len(sync) + 1, interval):
        bits[start : start + len(sync)] = sync
    return gfsk(bits, 8, 64_000, 2_000, 0.3)


def provoice(
    rng: np.random.Generator, seconds: float, *, single: bool = False, damaged: bool = False
) -> IQ:
    bits = random_bits(rng, round(seconds * 9_600))
    words = ("13131333111311311133113311331133", "31131311331331111133131311311133")
    for n, start in enumerate(range(53, bits.size - 31, 1_200)):
        sync = [int(symbol == "1") for symbol in words[n % 2]]
        sync[15] ^= damaged
        bits[start : start + 32] = sync
        if single:
            break
    return gfsk(bits, 8, 76_800, 2_400, 0.5)


GENERATORS = (
    Generator("tetrapol", 64_000, 9_000, (360_000_000, 370_000_000), tetrapol),
    Generator("provoice", 76_800, 12_000, (851_000_000, 859_000_000), provoice),
)
