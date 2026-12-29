"""Burst boundaries, signal projections and line coding for packet detectors."""

from functools import cache
from typing import Literal

import numpy as np
from numpy.typing import NDArray


def burst_edges(active: NDArray) -> NDArray:
    """Return half-open runs, including those touching either end of the cut."""
    return np.flatnonzero(np.diff(active, prepend=False, append=False)).reshape(-1, 2)


def coherent_2fsk(iq: NDArray, rate: int, frequencies: NDArray) -> NDArray:
    """Project onto both fitted lines at modulation index one, high minus low."""
    base = iq * np.exp((-2j * np.pi / rate) * frequencies[:, None] * np.arange(len(iq)))
    low, high = (base / base.mean(axis=1)[:, None]).real
    return high - low


def manchester(chips: NDArray[np.uint8], *, chip: Literal[0, 1]) -> NDArray[np.uint8]:
    """Take the selected chip of each pair up to the first missing transition."""
    pairs = chips[: chips.size // 2 * 2].reshape(-1, 2)
    broken = np.flatnonzero(pairs[:, 0] == pairs[:, 1])
    return pairs[: int(broken[0]) if broken.size else len(pairs), chip]


@cache
def pn9_whiten(count: int) -> NDArray[np.uint8]:
    """Return the CCITT x^9 + x^5 + 1 mask starting with nine ones, in bit order."""
    out = [1] * 9
    while len(out) < count:
        out.append(out[-9] ^ out[-4])
    return np.array(out[:count], np.uint8)


@cache
def _crc_table(polynomial: int) -> tuple[int, ...]:
    out = []
    for value in range(256):
        value <<= 8
        for _ in range(8):
            value = (value << 1 ^ polynomial if value & 0x8000 else value << 1) & 0xFFFF
        out.append(value)
    return tuple(out)


def crc16(data: bytes, polynomial: int, start: int) -> int:
    """Return the MSB-first CRC-16 remainder before any final inversion."""
    table = _crc_table(polynomial)
    for byte in data:
        start = (start << 8 & 0xFFFF) ^ table[start >> 8 ^ byte]
    return start


def crc8(data: bytes, polynomial: int, start: int) -> int:
    """Return the MSB-first CRC-8 remainder before any final inversion."""
    for byte in data:
        start ^= byte
        for _ in range(8):
            start = (start << 1 ^ (polynomial if start & 0x80 else 0)) & 0xFF
    return start


def reflected_crc(data: bytes, polynomial: int) -> int:
    """Return the LSB-first remainder from zero, using a reflected polynomial."""
    value = 0
    for byte in data:
        value ^= byte
        for _ in range(8):
            value = (value >> 1) ^ (polynomial if value & 1 else 0)
    return value
