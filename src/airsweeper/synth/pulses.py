"""Synthetic pulse trains and length-framed binary FSK for measurement tests."""

import numpy as np

from airsweeper.synth.base import bits_of, crc


def ppm(rng, bits, copies, *, word=None):
    """Repeat random data or a supplied sensor word, most significant bit first."""
    high, short, long, separator = (490, 980, 1950, 3900) if bits == 36 else (240, 278, 636, 1820)
    if bits == 40:
        high, short, long, separator = 550, 1900, 4100, 12000
    row = [np.ones(high)]
    data = rng.integers(2, size=bits) if word is None else map(int, f"{word:0{bits}b}")
    for bit in data:
        row.extend([np.zeros(long if bit else short), np.ones(high)])
    row.append(np.zeros(separator))
    return np.pad(np.tile(np.concatenate(row), copies)[::4], 5000), 250000


def checked_bits(bits):
    """Fill the terminal octet after reflecting the covered octets for MAXIM-DOW."""
    reflected = bits[8:-8].reshape(-1, 8)[:, ::-1].ravel()
    return np.concatenate([bits[:-8], bits_of(crc(reflected, 0x31, 8), 8)[::-1]])


def fsk(rng, length, *, size=25, flip=None, truncate=0):
    header = np.unpackbits(np.array([85] * 8 + [45, 212, length], dtype=np.uint8))
    body = checked_bits(np.unpackbits(rng.integers(256, size=size, dtype=np.uint8)))
    if flip is not None:
        body[flip] ^= 1
    bits = np.concatenate([header, body[: len(body) - truncate]])
    tones = np.repeat(np.where(bits, 18000.0, -18000.0), 8)
    return np.pad(np.exp(2j * np.pi * np.cumsum(tones) / 240000), 5000), 240000
