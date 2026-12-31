"""Burst boundaries, signal projections and line coding for packet detectors."""

from collections.abc import Iterator
from functools import cache
from typing import Literal

import numpy as np
from numpy.typing import NDArray
from scipy import fft

type Floats = NDArray[np.floating]


def burst_edges(active: NDArray) -> NDArray:
    """Return half-open runs, including those touching either end of the cut."""
    return np.flatnonzero(np.diff(active, prepend=False, append=False)).reshape(-1, 2)


def burst_gate(active: NDArray, gap: float) -> Iterator[tuple[int, int]]:
    """Join runs separated by fewer than gap samples within one contiguous cut."""
    edges = burst_edges(active)
    if not edges.size:
        return
    runs = iter(edges.tolist())
    start, stop = next(runs)
    for a, b in runs:
        if a - stop >= gap:
            yield start, stop
            start = a
        stop = b
    yield start, stop


def ook_slice(envelope: Floats, floor: float, level: float) -> NDArray[np.int64]:
    """Return keyed runs after rejecting weak peaks and bridging short dropouts."""
    edges = burst_edges(envelope > floor + 0.45 * (level - floor))
    if not edges.size:
        return edges
    least = 0.3 * float(np.median(edges[:, 1] - edges[:, 0]))
    tops = np.maximum.reduceat(envelope, edges[:, 0])
    edges = edges[(edges[:, 1] - edges[:, 0] > least) & (tops > floor + 0.65 * (level - floor))]
    if not edges.size:
        return edges
    apart = np.flatnonzero(edges[1:, 0] - edges[:-1, 1] > least)
    return np.stack(
        [edges[np.append(0, apart + 1), 0], edges[np.append(apart, edges.shape[0] - 1), 1]], axis=1
    )


def fsk_discrim(iq: NDArray, rate_hz: float) -> Floats:
    """Return instantaneous frequency in Hz for each adjacent pair of samples."""
    return np.angle(iq[1:] * iq[:-1].conj()) * (rate_hz / (2 * np.pi))


def clock_fit(track: Floats, nominal: float, tolerance: float) -> float:
    """Fit samples per symbol from tone changes within a fractional tolerance."""
    # Squaring makes both directions of a transition add at the symbol rate.
    # Keep about eight samples per symbol, even on a wide channel.
    step = max(1, int(nominal / 8))
    delay = max(1, round(nominal / 2))
    edges = (track[delay::step] - track[:-delay:step]) ** 2
    if not edges.size or nominal <= 2:
        return nominal
    size = fft.next_fast_len(8 * edges.size)
    spectrum = np.abs(fft.rfft(edges - edges.mean(), size))
    centre = size * step / nominal
    low = max(1, round(centre * (1 - tolerance)))
    high = min(spectrum.size - 2, round(centre * (1 + tolerance)))
    if low > high:
        return nominal
    peak = low + int(np.argmax(spectrum[low : high + 1]))
    left, top, right = spectrum[peak - 1 : peak + 2]
    if top == 0:
        return nominal
    # Interpolate the peak so that bin rounding does not accumulate over a long packet.
    shift = 0.5 * (right - left) / (2 * top - left - right) if top > max(left, right) else 0.0
    ratio = np.clip((peak + shift) / centre, 1 - tolerance, 1 + tolerance)
    return float(nominal / ratio)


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


def crc_check(
    frame: bytes,
    polynomial: int,
    start: int,
    *,
    xor: int = 0,
    order: Literal["big", "little"] = "big",
) -> bool:
    """Check a terminal CRC-16 over all preceding octets in the supplied frame."""
    return len(frame) >= 2 and crc16(frame[:-2], polynomial, start) ^ xor == int.from_bytes(
        frame[-2:], order
    )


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
