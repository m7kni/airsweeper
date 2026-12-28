"""Invented direct FSK bursts with the two markers of WO1997045962A1, Figure 5."""

from __future__ import annotations

import numpy as np

from airsweeper.synth.base import IQ, Generator, bits_of, crc, fm, random_bits

RATE = 25_000


def burst(
    rng: np.random.Generator,
    *,
    leading: bool = False,
    symbol_ms: float = 17.92,
    deviation: float = 2500,
    flip: int | None = None,
) -> IQ:
    """Put one spare bit opposite the other edge of a random checked word."""
    marker = bits_of(0x58D0, 16)
    data = random_bits(rng, 39)
    word = np.concatenate([data, bits_of(crc(data, 0xDB2777, 24), 24)])
    middle = np.insert(word, 0, 1 - word[-1]) if leading else np.append(word, 1 - word[0])
    frame = np.concatenate([marker, middle, marker])
    if flip is not None:
        frame[flip] ^= 1
    samples = RATE * symbol_ms / 1000
    symbols = (np.arange(round(frame.size * samples)) / samples).astype(int)
    return fm(np.where(frame[symbols], deviation, -deviation).astype(float), RATE)


def make(rng: np.random.Generator, seconds: float) -> IQ:
    wave = burst(rng, leading=bool(rng.integers(2)), deviation=rng.uniform(2130, 2500))
    size = round(RATE * seconds)
    start = min(1000, max(0, size - wave.size))
    return np.pad(wave[:size], (start, max(0, size - start - wave.size)))


GENERATORS = (Generator("slowlink", RATE, 5500, (173_000_000, 174_000_000), make, min_seconds=2),)
