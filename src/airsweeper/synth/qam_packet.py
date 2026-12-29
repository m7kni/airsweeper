"""Invented QAM packet bursts in the measured format that the qam_packet detector describes."""

from __future__ import annotations

from functools import partial

import numpy as np

from airsweeper.synth.base import IQ, Bits, Generator, bits_of, rrc_taps, shape, unit
from airsweeper.synth.hdlc import fcs
from airsweeper.synth.srd import repeat

RATE = 80_000
SPS = 8
GENERATOR = 1 << 56 | 0x2B7F8913932C11  # of the BCH(127,71) code


def _code(data: bytes) -> bytes:
    """Seven parity bytes for up to eight data bytes. Every unused data bit is zero."""
    word = 0
    for i, byte in enumerate(data):
        word ^= byte << (56 - 8 * i)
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


def _qam(bits: Bits, mode: int) -> np.ndarray:
    """Gray labels on each axis, with the outer corner at the carrier level."""
    levels = np.array([-3, -1, 3, 1] if mode == 1 else [-7, -5, -1, -3, 7, 5, 1, 3])
    high, low = (bits.reshape(-1, 2, mode + 1) @ (1 << np.arange(mode, -1, -1))).T
    return 1.07 * (levels[high] - 1j * levels[low]) * (1 - 1j) / (2 * levels.max())


def _packet(
    rng: np.random.Generator, data: int, qam: bool | int, fault: str, errors: int
) -> np.ndarray:
    mode = 1 if qam == 16 else 2 if qam else 0
    body = rng.bytes(data)
    sent = body if mode else coded(body)
    length = len(sent)
    # The BCH encoder works with the first bit at the high end of each byte.
    # The frame check takes that same bit first, at the low end.
    bits = np.unpackbits(np.frombuffer(sent, np.uint8))
    crc = fcs(np.packbits(bits, bitorder="little").tobytes())
    if fault in ("crc", "parity"):
        crc = bytes([crc[0] ^ 1, crc[1]])
    if fault == "parity":
        errors = 5
    # Damage the first word after computing the frame check.
    words = 1 if mode else -(-data // 8)
    for i in range(errors):
        bits[(i // 8) * words * 8 + i % 8] ^= 1
    bits = np.r_[bits, np.unpackbits(np.frombuffer(crc, np.uint8), bitorder="little")]
    marked = np.insert(bits, range(0, bits.size, 8), 0)
    scrambled = marked ^ _mask(marked.size) ^ 1
    if fault == "scrambler":
        scrambled = marked
    per = 2 * (mode + 1)
    scrambled = np.r_[scrambled, rng.integers(0, 2, -scrambled.size % per, np.uint8)]
    flags = [int(mode == 2 and length in (17, 38, 46, 70)), int(bool(mode))]
    header = np.r_[bits_of(mode, 2), 0, bits_of(length, 9)[::-1], np.zeros(4), flags].astype(
        np.uint8
    )
    payload = _qam(scrambled, mode) if mode else _qpsk(scrambled)
    return np.r_[_qpsk(header), payload]


def frame(
    rng: np.random.Generator,
    *,
    data: int = 64,
    qam: bool | int = False,
    fault: str = "",
    errors: int = 0,
    filler: bool = False,
) -> IQ:
    """One burst. True selects 64QAM. Use 16 for 16QAM or False for coded QPSK."""
    if filler:
        fill = _mask(2 * int(rng.integers(42, 142)) - 3)
        fill[-5:] ^= np.array([1, 0, 1, 1, 1], np.uint8)
        packet = _qpsk(np.r_[np.array([0, 0, 1], np.uint8), fill])
    else:
        packet = _packet(rng, data, qam, fault, errors)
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
            packet,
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
