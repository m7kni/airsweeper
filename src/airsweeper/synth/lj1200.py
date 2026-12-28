"""Invented LJ1200 tower words modulated as continuous-phase audio FSK on FM."""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np

from airsweeper.synth.base import IQ, Generator, bits_of, crc, random_bits, unit

RATE = 48_000
SYNC = b"\x55\x0f"
ADDRESS = 0x7B3D591  # invented


def tower(rows: Sequence[bytes], baud: float = 1200, rate: int = RATE) -> IQ:
    bits = np.unpackbits(np.frombuffer(b"\x55" * 16 + b"".join(rows), dtype="u1"))
    symbols = (np.arange(int(len(bits) * rate / baud)) * baud / rate).astype(int)
    tone = np.where(bits[symbols], baud, 1.5 * baud)
    audio = np.sin(np.cumsum(tone) * (2 * np.pi / rate))
    iq = np.exp(2j * np.pi * np.cumsum(audio) * 2200 / rate)
    return np.pad(iq, rate // 8).astype("c8")


def command(rng: np.random.Generator, function: int, address: int) -> bytes:
    """Two unchecked octets, then the function and address, low bit first, under a CRC-16."""
    body = np.concatenate([bits_of(function, 4)[::-1], bits_of(address, 28)[::-1]])
    check = bits_of(crc(body, 0x6F63, 16), 16)
    return SYNC + rng.bytes(2) + np.packbits(np.concatenate([body, check])).tobytes()


def protected(rng: np.random.Generator) -> bytes:
    """Four odd parity bits, 42 information bits and the 18 check bits of a BCH(63,45) code."""
    word = random_bits(rng, 42)
    parity = 1 - word[4:36].reshape(4, 8).sum(axis=1) % 2
    check = bits_of(crc(word, 0x382CF, 18), 18)
    return SYNC + np.packbits(np.concatenate([parity, word, check]).astype(np.uint8)).tobytes()


def trains(rng: np.random.Generator, seconds: float) -> IQ:
    """Ten rows of both layouts, then a second or more of silence."""
    out = np.zeros(round(seconds * RATE), np.complex64)
    start = 0
    while start < out.size:
        rows = [command(rng, 4, ADDRESS)]
        for index in range(9):
            row = protected(rng) if index % 2 else command(rng, 4, int(rng.integers(1 << 28)))
            rows.append(row)
        wave = tower(rows, float(rng.choice([1190.25, 1200])))[: out.size - start]
        out[start : start + wave.size] = wave
        start += wave.size + round(rng.uniform(1, 2) * RATE)
    return unit(out)


GENERATORS = (
    Generator(
        "lj1200",
        RATE,
        8_000,
        (173_000_000, 174_000_000),
        trains,
        markers=(f"{ADDRESS:07X}", str(ADDRESS)),
    ),
)
