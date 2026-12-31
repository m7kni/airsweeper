"""Invented ICAO Annex 10 IV Mode A/C pulse triplets, with no messages or targets."""

from __future__ import annotations

import numpy as np

from airsweeper.synth.base import IQ, Generator


def triplets(
    rng: np.random.Generator,
    seconds: float,
    *,
    p2_us: float | None = 2.0,
    p3_us: tuple[float, float] = (8.0, 21.0),
    fourth: bool = False,
    width_us: float = 0.8,
) -> IQ:
    rate = 10_000_000
    iq = np.zeros(round(seconds * rate), dtype=np.complex64)
    width = round(width_us * 10)
    for index, start in enumerate(range(80_000, iq.size - 300, 100_000)):
        offsets = [0.0, p3_us[index % 2]]
        if p2_us is not None:
            offsets.append(p2_us)
        if fourth:
            offsets.append(offsets[1] + 2.0)
        phase = np.exp(2j * np.pi * rng.random())
        for offset in offsets:
            at = start + round(10 * offset)
            iq[at : at + width] = phase
    return iq


GENERATORS = (
    Generator(
        "legacy-interrogation",
        10_000_000,
        2_500_000,
        (1_030_000_000, 1_030_000_000),
        triplets,
        min_rate_hz=6_000_000,
    ),
)
