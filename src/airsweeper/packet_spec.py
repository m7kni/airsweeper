"""Empirical length-prefixed 2-FSK. An alternating preamble and length are not a checksum.

Use parse_packet_spec on TOML text. Both readers pass a window of complex samples
through the same burst, clock and frame tests. Only timing, offset and size leave
that path. Version 1 assumes NRZ, high tone one, MSB first and no whitening.

See data/packets/fsk-length-30k.toml for a complete document. Burst duration
and mean absolute deviation must lie strictly between the given bounds. Sync
starts after an inclusive range of alternating symbols, with at most the given
number of missed transitions. The first octet after sync counts the following
payload octets. The measured tail may differ by less than one octet because
thresholding can clip or extend either end. There is no check field in this
format. Validate any future checked format separately before raising certainty.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass, field

import numpy as np
from numpy.typing import NDArray
from scipy import ndimage, signal

from airsweeper.channel import percentile
from airsweeper.model import Certainty


@dataclass(frozen=True, slots=True)
class PacketSpec:
    """A validated framing rule. The spec cannot set its own certainty or emit payloads."""

    baud: int
    deviation_hz: tuple[int, int]
    max_offset_hz: int
    burst_symbols: tuple[int, int]
    preamble_symbols: tuple[int, int]
    missed_transitions: int
    sync: bytes
    lengths: tuple[int, ...]
    tail_tolerance_bits: int

    certainty: Certainty = field(default=Certainty.MEASURED, init=False)

    def _length(self, bits: NDArray[np.bool_]) -> int | None:
        first, last = self.preamble_symbols
        marker = np.unpackbits(np.frombuffer(self.sync, dtype=np.uint8)).tobytes()
        pos = bits.tobytes().find(marker, first, last + len(marker))
        if pos < 0 or np.count_nonzero(np.diff(bits[:pos])) < pos - 1 - self.missed_transitions:
            return None
        body = pos + len(marker) + 8
        if len(bits) < body:
            return None
        size = int(np.packbits(bits[body - 8 : body])[0])
        if size in self.lengths and abs(len(bits) - body - size * 8) <= self.tail_tolerance_bits:
            return size
        return None

    def bursts(self, x: NDArray[np.complex64], fs: int) -> Iterator[tuple[int, float, int]]:
        """Yield start sample, offset in Hz and payload octets within a contiguous window."""
        step = fs / self.baud
        shortest, longest = self.burst_symbols
        if step < 10 / 3 or len(x) < shortest * step:
            return
        # Empirical filter, power and clock choices for this family, in symbol units.
        taps = signal.firwin(round(4 * step) | 1, 1.5 * self.baud, fs=fs).astype("f4")
        y = signal.fftconvolve(x, taps, mode="same")
        power = ndimage.uniform_filter1d(abs(y) ** 2, round(3 * step))
        floor = percentile(power, 10)
        active = ndimage.binary_closing(power > 8 * floor, iterations=round(2 * step))
        edges = np.flatnonzero(np.diff(np.r_[False, active, False])).reshape(-1, 2)
        for lo, hi in edges:
            if not shortest * step < hi - lo < longest * step:
                continue
            if np.vdot(y[lo:hi], y[lo:hi]).real < 0.18 * np.vdot(x[lo:hi], x[lo:hi]).real:
                continue
            # Refine both ends against the plateau to limit dependence on SNR.
            level = np.median(power[lo:hi]) * 0.26
            ix = np.flatnonzero(power[lo:hi] > level)
            if not len(ix):
                continue
            a, b = lo + ix[0], lo + ix[-1] + 1
            fm = np.angle(y[a + 1 : b] * y[a : b - 1].conj()) * fs / (2 * np.pi)
            fm = ndimage.uniform_filter1d(fm, round(step * 0.69))
            i = np.arange(len(fm) - 1)
            phase = np.angle(np.sum(abs(np.diff(fm)) * np.exp(2j * np.pi * i / step)))
            ticks = np.arange((phase / (2 * np.pi) + 0.5) % 1 * step, len(fm) - 1, step)
            z = fm[ticks.round().astype(int)]
            if len(z) < self.preamble_symbols[0]:
                continue
            u = z[: self.preamble_symbols[0]]
            offset = float(np.mean(u))
            low, high = self.deviation_hz
            if abs(offset) > self.max_offset_hz or not low < np.mean(abs(u - offset)) < high:
                continue
            size = self._length(z > offset)
            if size is not None:
                yield int(a), offset, size


def _number(value: object, key: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{key} needs an integer in {minimum}..{maximum}")
    return value


def parse_packet_spec(text: str) -> PacketSpec:
    """Compile one TOML document. Reject unknown keys, unsupported checks and impossible gates."""
    data = tomllib.loads(text)

    def number(key: str, minimum: int, maximum: int) -> int:
        return _number(data.pop(key, None), key, minimum, maximum)

    def bounds(key: str, minimum: int, maximum: int) -> tuple[int, int]:
        values = data.pop(key, None)
        if not isinstance(values, list) or len(values) != 2:
            raise ValueError(f"{key} needs two bounds")
        lo = _number(values[0], key, minimum, maximum - 1)
        return lo, _number(values[1], key, lo + 1, maximum)

    number("version", 1, 1)
    if data.pop("format", None) != "2-fsk-length-u8":
        raise ValueError("expected format 2-fsk-length-u8")
    baud = number("baud", 100, 1_000_000)
    deviation = bounds("deviation_hz", 1, baud)
    offset = number("max_offset_hz", 0, baud)
    burst = bounds("burst_symbols", 1, 4096)
    preamble = bounds("preamble_symbols", 16, 1024)
    misses = number("missed_transitions", 0, preamble[0] // 4)
    marker = data.pop("sync", None)
    if not isinstance(marker, str) or not re.fullmatch(r"(?:[0-9a-fA-F]{2}){2,16}", marker):
        raise ValueError("sync needs 2 to 16 hexadecimal octets")
    sync = bytes.fromhex(marker)
    sizes = data.pop("lengths", None)
    if not isinstance(sizes, list) or not 1 <= len(sizes) <= 255:
        raise ValueError("lengths needs a list of payload sizes")
    lengths = tuple(_number(size, "lengths", 1, 255) for size in sizes)
    tolerance = number("tail_tolerance_bits", 0, 7)
    if data:
        raise ValueError(f"unknown packet spec key: {next(iter(data))}")
    for size in lengths:
        symbols = (len(sync) + 1 + size) * 8
        if not burst[0] < preamble[0] + symbols <= preamble[1] + symbols < burst[1]:
            raise ValueError("burst_symbols must contain every allowed frame length")
    return PacketSpec(baud, deviation, offset, burst, preamble, misses, sync, lengths, tolerance)
