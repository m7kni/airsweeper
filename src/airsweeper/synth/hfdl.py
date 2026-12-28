"""Invented bursts on the ICAO Annex 10, Volume III, Part I, Chapter 11 HFDL clocks.

Only the 1,800 Bd and 13 slots per 32 s frame are modelled. The common BPSK
training symbols, shaping, keying times and following random phases are test
choices, not a valid transmission or a copy of the standard's bit patterns.
"""

from __future__ import annotations

import numpy as np

from airsweeper.synth.base import IQ, Generator, random_bits, rrc_taps, shape, unit

RATE = 14_400


def bursts(
    rng: np.random.Generator,
    seconds: float,
    *,
    period: float = 32 / 13,
    baud: int = 1800,
    common: bool = True,
) -> IQ:
    """Key a fresh random signal each slot, optionally repeating its training prefix."""
    out = np.zeros(round(seconds * RATE), np.complex64)
    sps = RATE // baud
    prefix = 2.0 * random_bits(rng, baud // 4) - 1
    for start in np.arange(0.06, seconds, period):
        first = round(start * RATE)
        symbols = np.exp(0.5j * np.pi * rng.integers(4, size=2 * baud))
        symbols[: prefix.size] = prefix if common else 2.0 * random_bits(rng, prefix.size) - 1
        wave = unit(shape(symbols, sps, rrc_taps(sps, 0.35)))
        phase = (
            rng.uniform(-np.pi, np.pi)
            + rng.uniform(-40, 40) * 2 * np.pi * np.arange(wave.size) / RATE
        )
        part = out[first : first + wave.size]
        part[:] = (wave * np.exp(1j * phase))[: part.size]
    return out


GENERATORS = (Generator("hfdl", RATE, 3000, (2_850_000, 22_000_000), bursts, min_seconds=4.6),)
