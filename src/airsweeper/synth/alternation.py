"""Invented FM pulses with alternating tones and an optional random tail."""

from __future__ import annotations

import numpy as np

from airsweeper.synth.base import IQ, Generator, fm


def pair(
    rng: np.random.Generator,
    *,
    extended_first: bool = False,
    level: float = 1.0,
    rate: int = 32000,
    interrupted: bool = False,
) -> IQ:
    """Two noisy pulses at 512 ksample/s, with starts 3 ms apart.

    The interruption holds the offset for four cycles without cutting power.
    The extra section has arbitrary tones, not a message.
    """
    noise = rng.normal(size=4096) + 1j * rng.normal(size=4096)
    out = (0.03 * noise).astype(np.complex64)
    for start, extended in ((512, extended_first), (2048, not extended_first)):
        time = np.arange(256) / 512000
        hz = 34000 * np.sin(2 * np.pi * rate * time + rng.uniform(0, 2 * np.pi))
        if interrupted:
            hz[96:160] = 0
        if extended:
            hz = np.r_[hz, np.full(8, 26000), np.repeat(rng.choice([-26000, 26000], 35), 8)]
        out[start : start + hz.size] += level * fm(hz + rng.uniform(-4000, 4000), 512000)
    return out


def isolated(
    rng: np.random.Generator,
    length: int,
    level: float,
    *,
    dip: slice = slice(0, 0),
) -> IQ:
    """One invented 250 ksample/s pulse with a controllable power dip."""
    t = np.arange(130) / 250000
    lead = 34000 * np.sin(2 * np.pi * 32000 * t + rng.uniform(0, 2 * np.pi))
    # Symbol 32 begins after 125 samples. Keep the opening phase arbitrary.
    if length > 130:
        lead[125:] = 16000
    hz = np.r_[lead, np.full(length - lead.size, 16000)]
    burst = level * fm(hz, 250000)
    burst[dip] = 0
    noise = rng.normal(size=800) + 1j * rng.normal(size=800)
    out = (0.03 * noise).astype(np.complex64)
    out[200 : 200 + length] += burst
    return out


def pulses(rng: np.random.Generator, seconds: float) -> IQ:
    out = np.zeros(round(512000 * seconds), np.complex64)
    for at in range(8000, len(out) - 600, 6000):
        levels = np.tile([-1, 1], 16)
        suffix = np.r_[1, rng.choice([-1, 1], 39)] if rng.integers(2) else [-1]
        levels = np.r_[levels, suffix]
        hz = np.repeat(levels, 8) * 26000 + rng.uniform(-4000, 4000)
        out[at : at + len(hz)] = fm(hz, 512000)
    return out


GENERATORS = (Generator("alternating-pulse", 512000, 120000, (863000000, 870000000), pulses),)
