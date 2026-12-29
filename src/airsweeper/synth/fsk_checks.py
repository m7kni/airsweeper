"""Invented frames for empirical two-tone formats, with random opaque bodies."""

from functools import partial

import numpy as np

from airsweeper.synth.base import IQ, Bits, Generator, bits_of, crc, fm, random_bits

RATE = 200_000


def _pairs(bits: Bits) -> Bits:
    return np.column_stack((bits, 1 - bits)).ravel()


def packet(
    rng: np.random.Generator,
    baud: int,
    *,
    bad: bool = False,
    long: bool = False,
    bad_sum: bool = False,
) -> IQ:
    """Make one transmission, optionally with a flipped check bit."""
    if baud == 24100:
        body = rng.bytes(13)
        data = np.unpackbits(np.frombuffer(body + bytes([(sum(body) + bad_sum) % 256]), np.uint8))
        check = bits_of(crc(data, 0x8005, 16, 0xFFFF) ^ bad, 16)
        chips = np.r_[np.tile([1, 0], 16), bits_of(0x9AD3, 16), data, check]
        dev = 32000
    elif baud == 9600:
        data = np.r_[bits_of(14, 8), random_bits(rng, 112)]
        check = bits_of(crc(data, 7, 8) ^ bad, 8)
        chips = np.r_[np.tile([0, 1], 40), bits_of(0x2DD4, 16), data, check]
        dev = 28800
    elif baud == 15625:
        data = random_bits(rng, 81)
        check = bits_of(crc(data, 0x8F, 10, 0x3AA) ^ bad, 10)
        chips = np.r_[
            np.tile([0, 1], 200),
            _pairs(random_bits(rng, 48)),
            bits_of(0x54CD, 16),
            0,
            _pairs(np.r_[data, check]),
            0,
            0,
        ]
        dev = 7812
    else:
        data = random_bits(rng, 112 if long else 40)
        check = bits_of(crc(data, 0x1D, 8, 255) ^ bad, 8)
        start = np.r_[
            np.full(24, int(long), np.uint8), int(not long), bits_of(0xB3 if long else 0x4C, 8)
        ]
        chips = np.r_[_pairs(np.r_[start, data, check]), 1, 1, 1, 1]
        dev = 8500
    indices = np.arange(round(chips.size * RATE / baud)) * baud // RATE
    return fm(np.where(chips[indices], dev, -dev), RATE)


def _make(rng: np.random.Generator, seconds: float, *, baud: int) -> IQ:
    out = np.zeros(round(seconds * RATE), np.complex64)
    for i, start in enumerate(range(RATE // 12, out.size, RATE // 4)):
        wave = packet(rng, baud, long=bool(i % 2))
        out[start : start + wave.size] = wave[: out.size - start]
    return out


GENERATORS = tuple(
    Generator(name, RATE, width, (400_000_000, 500_000_000), partial(_make, baud=baud))
    for name, baud, width in (
        ("fsk-24100", 24100, 100000),
        ("fsk-9600-crc8", 9600, 80000),
        ("manchester-15625-crc10", 15625, 35000),
        ("manchester-16000-crc8", 16000, 35000),
    )
)
