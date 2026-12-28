"""Synthetic pulse trains and length-framed binary FSK for measurement tests."""

import numpy as np


def ppm(rng, bits, copies, *, word=None):
    """Repeat random data or a supplied sensor word, most significant bit first."""
    high, short, long, separator = (490, 980, 1950, 3900) if bits == 36 else (240, 278, 636, 1820)
    row = [np.ones(high)]
    data = rng.integers(2, size=bits) if word is None else map(int, f"{word:0{bits}b}")
    for bit in data:
        row.extend([np.zeros(long if bit else short), np.ones(high)])
    row.append(np.zeros(separator))
    return np.pad(np.tile(np.concatenate(row), copies)[::4], 5000), 250000


def fsk(rng, length):
    bits = np.unpackbits(
        np.array([85] * 8 + [45, 212, length] + list(rng.integers(256, size=25)), dtype=np.uint8)
    )
    tones = np.repeat(np.where(bits, 18000.0, -18000.0), 8)
    return np.pad(np.exp(2j * np.pi * np.cumsum(tones) / 240000), 5000), 240000
