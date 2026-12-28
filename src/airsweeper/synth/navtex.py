"""Invented NAVTEX test bulletin (ITU-R M.540, ITU-R M.476 mode B).

Only the framing, an invented test heading and a short test pattern are sent.
The phasing interval is shortened to fit a sweep recording.
"""

from __future__ import annotations

import numpy as np

from airsweeper.synth.base import IQ, Generator, fm, unit

RATE = 12_000
ALPHA, REP = 0x0F, 0x66
CR, LF, FIGURES, LETTERS = 0x78, 0x6C, 0x36, 0x5A


def sequence(rng: np.random.Generator) -> list[int]:
    """Interleave first transmissions and delayed repeats, least significant bit first."""
    digits = rng.choice([0x2E, 0x27, 0x56, 0x55, 0x74, 0x2B, 0x4E, 0x4D, 0x71, 0x2D], 2)
    header = [0x63, 0x1D, 0x63, 0x1D, 0x5C, 0x3A, 0x56, FIGURES, *digits.tolist(), LETTERS]
    pattern = [0x74, 0x56, 0x4B, 0x74]
    message = [*header, CR, LF, *pattern, CR, LF, *[0x59] * 4, CR, LF]
    sent = [REP, ALPHA] * 10
    for i, word in enumerate(message):
        sent.extend((word, message[i - 2] if i >= 2 else ALPHA))
    for word in message[-2:]:
        sent.extend((REP, word))
    sent.extend([REP, ALPHA] * 4)
    return [(word >> bit) & 1 for word in sent for bit in range(7)]


def navtex(rng: np.random.Generator, seconds: float) -> IQ:
    """100 baud binary FSK, 170 Hz shift, with a small tuning offset."""
    out = np.zeros(round(seconds * RATE), np.complex64)
    bits = np.repeat(sequence(rng), RATE // 100)
    tones = np.where(bits, -85.0, 85.0) + rng.uniform(-40, 40)
    start = int(rng.uniform(0.05, 0.2) * RATE)
    if start < out.size:
        burst = fm(tones, RATE)[: out.size - start]
        out[start : start + burst.size] = burst
    return unit(out)


GENERATORS = (Generator("navtex", RATE, 300, (518_000, 518_000), navtex, min_seconds=6.0),)
