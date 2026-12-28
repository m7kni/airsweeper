"""A generated two-way link: a caller polls, and a weaker unit answers each call."""

from __future__ import annotations

import numpy as np

from airsweeper.synth.base import IQ, Bits, Generator, fm, random_bits

RATE = 400_000


def packet(preamble: int, frame: Bits, *, baud: int = 20_000, carrier: float = 0) -> IQ:
    """Equal bits, then the frame, as Manchester pairs of tones 10.8 kHz from the carrier."""
    bits = np.r_[np.zeros(preamble, np.uint8), frame]
    symbols = np.column_stack((bits, 1 - bits)).ravel()
    return fm(np.repeat(np.where(symbols, 10_800, -10_800) + carrier, RATE // baud), RATE)


def polls(
    rng: np.random.Generator,
    seconds: float,
    *,
    preamble: int = 16,
    length: int = 114,
    baud: int = 20_000,
    blank: bool = True,
    fixed: bool = True,
) -> IQ:
    out = np.zeros(round(RATE * seconds), np.complex64)

    def place(at: int, wave: IQ) -> None:
        wave = wave[: max(0, out.size - at)]
        out[at : at + wave.size] = wave

    header, tail = random_bits(rng, 32), random_bits(rng, length - 97)
    # An answer is nine octets with a constant XOR. Neither polarity gives zero, which some
    # tyre sensors use as their check.
    seed = rng.permutation([0, 0, 0, 1, 1, 1, 1, 1])
    period = rng.uniform(0.5, 0.7)
    for turn in range(int(seconds / period) + 1):
        at = round((0.04 + turn * period) * RATE)
        if not fixed:
            header = random_bits(rng, 32)
        field = np.zeros(64, np.uint8) if blank and turn % 4 != 3 else random_bits(rng, 64)
        frame = np.r_[np.uint8(1), header, field, tail]
        place(at, packet(preamble, frame, baud=baud))
        octets = random_bits(rng, 64).reshape(8, 8)
        check = (octets.sum(axis=0, dtype=np.uint8) + seed) % 2
        answer = np.r_[np.uint8(1), octets.ravel(), check, np.uint8(1)]
        place(at + round(0.047 * RATE), 0.5 * packet(32, answer, carrier=-2_000))
    return out


GENERATORS = (
    Generator("polled-fsk-20k", RATE, 45_000, (433_050_000, 434_790_000), polls, min_seconds=1.5),
)
