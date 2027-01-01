"""Invented MDC1200 and FleetSync calling bursts. See airsweeper.calling for wire references."""

from functools import partial

import numpy as np

from airsweeper.synth.base import Generator, bits_of, crc, fm
from airsweeper.synth.trunking import mpt_checks

RATE = 48_000


def _mdc_block(payload, damage=False):
    info = np.unpackbits(np.frombuffer(payload, np.uint8), bitorder="little")
    check = crc(info, 0x1021, 16) ^ 65535 ^ int(damage)
    word = np.concatenate([info, bits_of(check, 16), np.zeros(8, np.uint8)])
    parity = np.convolve(word, [1, 0, 1, 0, 0, 1, 1])[:56] % 2
    return np.concatenate([word, parity]).reshape(16, 7).T.ravel()


def _mdc_symbols(*blocks):
    packet = np.concatenate([bits_of(0x07092A446F, 40), *blocks])
    return np.r_[1, packet[1:] == packet[:-1]]


def mdc(unit, damage=False):
    """Make a single MDC word with optional bad CRC and intact convolutional parity."""
    return _mdc_symbols(_mdc_block(b"\x01\x80" + unit.to_bytes(2), damage))


def mdc_double(opcode, unit, extra, *, damage_second=False):
    """Make a double MDC word; omit the tail with None or damage only its CRC."""
    first = _mdc_block(bytes([opcode, 0x80]) + unit.to_bytes(2))
    if extra is None:
        return _mdc_symbols(first)
    return _mdc_symbols(first, _mdc_block(extra, damage_second))


def fleet(unit, damage=False):
    """Make one automatic number identification block on invented fleet 102."""
    word = (0x0080 << 32) | (3 << 24) | ((unit - 999) << 12) | 23
    check = mpt_checks(word) ^ int(damage)
    return np.concatenate([bits_of(0xAAAA23EB, 32), bits_of(word, 48), bits_of(check, 16)])


def burst(data):
    """Modulate one public calling word and its alternating preamble on FM."""
    symbols = np.concatenate([np.tile([1, 0], 32), data])
    freq = np.repeat(np.where(symbols, 1200, 1800), RATE // 1200)
    return fm(1500 * np.sin(2 * np.pi * np.cumsum(freq) / RATE), RATE)


def _train(rng, seconds, encode, marker):
    out = np.zeros(round(seconds * RATE), np.complex64)
    start = int(rng.integers(0, RATE // 10))
    unit = marker
    while start < len(out):
        part = burst(encode(unit))[: len(out) - start]
        out[start : start + len(part)] = part
        start += len(part) + int(rng.integers(RATE // 8, RATE // 4))
        unit = int(rng.integers(1000, 4999))
    return out


GENERATORS = tuple(
    Generator(
        name,
        RATE,
        8000,
        (150_000_000, 155_000_000),
        partial(_train, encode=make, marker=marker),
        markers=(str(marker),),
    )
    for name, make, marker in (("mdc1200", mdc, 23145), ("fleetsync", fleet, 2044))
)
