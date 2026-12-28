"""Invented 64 kbaud FM pulses. The extension uses unrelated random tones."""

from __future__ import annotations

import numpy as np

from airsweeper.synth.base import IQ, Generator, fm


def _burst(
    rng: np.random.Generator,
    extended: bool,
    sample_rate: int,
    rate: int = 32000,
    interrupted: bool = False,
) -> IQ:
    tones = np.array([1] * 4 + [-1, 1] * 13 + [-1, -1, 1 if extended else -1])
    if interrupted:
        tones[12:20] = 0
    if extended:
        tones = np.r_[tones, rng.choice([-1, 1], 36)]
    samples = sample_rate / (2 * rate)
    indices = ((np.arange(round(samples * tones.size)) + 0.5) / samples).astype(int)
    drift = np.linspace(*rng.uniform(-4000, 4000, 2), indices.size)
    return fm(tones[indices] * 24000 + drift, sample_rate)


def pair(
    rng: np.random.Generator,
    *,
    extended_first: bool = False,
    level: float = 1.0,
    rate: int = 32000,
    interrupted: bool = False,
) -> IQ:
    """Two noisy pulses at 512 ksample/s, with starts 3 ms apart."""
    noise = rng.normal(size=4096) + 1j * rng.normal(size=4096)
    out = (0.03 * noise).astype(np.complex64)
    for start, extended in ((512, extended_first), (2048, not extended_first)):
        burst = _burst(rng, extended, 512000, rate, interrupted)
        out[start : start + burst.size] += level * burst
    return out


def isolated(
    rng: np.random.Generator,
    length: int,
    level: float,
    *,
    dip: slice = slice(0, 0),
) -> IQ:
    """One invented 250 ksample/s pulse with a controllable power dip."""
    burst = level * _burst(rng, length == 270, 250000)
    burst[dip] = 0
    noise = rng.normal(size=800) + 1j * rng.normal(size=800)
    out = (0.03 * noise).astype(np.complex64)
    out[200 : 200 + burst.size] += burst
    return out


def pulses(rng: np.random.Generator, seconds: float) -> IQ:
    out = np.zeros(round(512000 * seconds), np.complex64)
    for at in range(8000, len(out) - 600, 6000):
        burst = _burst(rng, bool(rng.integers(2)), 512000)
        out[at : at + burst.size] = burst
    return out


GENERATORS = (Generator("alternating-pulse", 512000, 120000, (863000000, 870000000), pulses),)
