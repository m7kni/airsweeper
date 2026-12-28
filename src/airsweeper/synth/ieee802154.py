"""Invented IEEE 802.15.4-2006 2450 MHz bursts (clauses 6.3 and 6.5).

The four-octet preamble and delimiter precede a length and invented symbols.
No MAC frames. Table 24 gives eight rotations and their odd-chip inversions.
"""

import numpy as np

from airsweeper.synth.base import IQ, Generator, bits_of

RATE = 4_000_000
_ZERO = bits_of(0xD9C3522E, 32)
_CODES = np.stack([np.roll(_ZERO, 4 * i) for i in range(16)])
_CODES[8:, 1::2] ^= 1


def bursts(rng: np.random.Generator, seconds: float) -> IQ:
    """Half-sine pulses two chips long, Q delayed by one chip."""
    out = np.zeros(round(seconds * RATE), np.complex64)
    for start in range(int(rng.integers(1000, 50000)), out.size, RATE // 20):
        size = int(rng.integers(8, 128))
        symbols = np.r_[
            np.zeros(8, int), 7, 10, size % 16, size // 16, rng.integers(16, size=2 * size)
        ]
        axes = 2.0 * _CODES[symbols].ravel() - 1
        impulses = np.zeros(2 * axes.size, np.complex64)
        impulses[::4] = axes[::2]
        impulses[2::4] = 1j * axes[1::2]
        pulse = np.sin(np.arange(4) * np.pi / 4)
        frame = np.convolve(impulses, pulse)
        out[start : start + frame.size] = frame[: out.size - start]
    return out


GENERATORS = (
    Generator(
        "ieee802154", RATE, 2_000_000, (2_405_000_000, 2_480_000_000), bursts, raster_hz=5_000_000
    ),
)
