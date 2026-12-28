"""Invented QAM packet bursts in the measured format that the qam_packet detector describes."""

from __future__ import annotations

from functools import partial

import numpy as np

from airsweeper.synth.base import IQ, Bits, Generator, bits_of, rrc_taps, shape, unit
from airsweeper.synth.srd import repeat

RATE = 80_000
SPS = 8
GENERATOR = 1 << 56 | 0x2B7F8913932C11  # of the BCH(127,71) code


def _code(data: bytes) -> bytes:
    """Seven parity bytes for up to eight data bytes. Every unused data bit is a one."""
    word = (1 << 71) - 1
    for i, byte in enumerate(data):
        word ^= (byte ^ 0xFF) << (56 - 8 * i)
    rest = word << 56
    for power in range(126, 55, -1):
        if rest >> power & 1:
            rest ^= GENERATOR << (power - 56)
    return rest.to_bytes(7, "big")


def coded(data: bytes) -> bytes:
    """Spread the data over codewords and send it a row at a time, then the parity."""
    words = -(-len(data) // 8)
    size, extra = divmod(len(data), words)
    columns, at = [], 0
    for word in range(words):
        step = size + (word < extra)
        columns.append(data[at : at + step])
        at += step
    parity = [_code(column) for column in columns]
    rows = [column[i] for i in range(size + 1) for column in columns if i < len(column)]
    return bytes(rows + [block[i] for i in range(7) for block in parity])


def _mask(size: int) -> Bits:
    """The scrambler, x^17 + x^12 + 1. The low bit of the register is the newest."""
    register, out = 0x1FFFF, []
    for _ in range(size):
        bit = (register >> 11 ^ register >> 16) & 1
        register = (register << 1 | bit) & 0x1FFFF
        out.append(bit)
    return np.array(out, np.uint8)


def _qpsk(bits: Bits) -> np.ndarray:
    pairs = bits.reshape(-1, 2)
    return 1j ** np.array([1, 2, 0, 3])[2 * pairs[:, 0] + pairs[:, 1]]


def _qam64(bits: Bits) -> np.ndarray:
    """Gray labels on eight levels each way, turned back by an eighth."""
    level = np.array([-7, -5, -1, -3, 7, 5, 1, 3])
    high, low = (bits.reshape(-1, 2, 3) @ np.array([4, 2, 1])).T
    return 0.115 * (level[high] - 1j * level[low]) * np.exp(-0.25j * np.pi)


def frame(rng: np.random.Generator, *, data: int = 64, qam: bool = False, fault: str = "") -> IQ:
    """One burst. A QPSK frame is coded. A 64QAM frame carries its bytes as they are."""
    body = rng.bytes(data)
    sent = bytearray(body if qam else coded(body))
    if fault == "parity":
        # Five wrong bits in the first codeword are one more than the reader puts right.
        for i in range(5):
            sent[i * -(-data // 8)] ^= 1
    marked = np.insert(
        np.unpackbits(np.frombuffer(bytes(sent), np.uint8)), range(0, 8 * len(sent), 8), 1
    )
    scrambled = marked ^ _mask(marked.size)
    if fault == "scrambler":
        scrambled = marked
    per = 6 if qam else 2
    scrambled = np.r_[scrambled, rng.integers(0, 2, -scrambled.size % per + 3 * per, np.uint8)]
    length = bits_of(2 * len(sent), 10)[::-1]
    header = np.r_[[int(qam), 0], length, bits_of(3 if qam else 0, 6)].astype(np.uint8)
    turns = [0, 0, 3, 0, 2, 2, 1, 1, 2, 2, 0, 3, 0, 2, 0]
    if fault == "mirror":
        turns = [-turn for turn in turns]
    if fault == "carrier":
        turns = [0] * 15
    symbols = np.concatenate(
        [
            np.full(28, 1.07),
            0.76 * 1j ** np.array(turns),
            np.full(11, 1.07),
            np.full(4, 0.48),
            _qpsk(header),
            _qam64(scrambled) if qam else _qpsk(scrambled),
        ]
    )
    padded = np.r_[np.zeros(6), symbols, np.zeros(6)]
    return unit(shape(padded, SPS, rrc_taps(SPS, 0.3, 12)))


def burst(rng: np.random.Generator) -> IQ:
    """Mostly short 64QAM frames, with a coded QPSK frame in every third place on average."""
    if rng.integers(3):
        return frame(rng, data=int(rng.integers(17, 70)), qam=True)
    return frame(rng, data=int(rng.integers(40, 110)))


GENERATORS = (
    Generator(
        "qam-packet-10k",
        RATE,
        11_000,
        (450_000_000, 470_000_000),
        partial(repeat, rate_hz=RATE, burst=burst, pause_s=(0.01, 0.06)),
    ),
)
