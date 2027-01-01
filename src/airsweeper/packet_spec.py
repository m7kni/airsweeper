"""Empirical length-prefixed 2-FSK. An alternating preamble and length are not a checksum.

Use parse_packet_spec on TOML text. Both readers pass a window of complex samples
through the same burst, clock and frame tests. Timing, offset and size leave that
path; a passing CRC-8 check also returns the verified frame and protected payload
bytes. Version 1 assumes NRZ, high tone one, MSB first and no whitening.

See data/packets/fsk-length-30k.toml for a complete document. Burst duration
and mean absolute deviation must lie strictly between the given bounds. Sync
starts after an inclusive range of alternating symbols, with at most the given
number of missed transitions. The first octet after sync counts the following
octets. Thresholding can shift either edge by a few bits. Keep the framing
measurement even with a short tail or a failed check. A trial needs the
entire terminal octet. The optional CRC-8/MAXIM-DOW parameters
come from the RevEng catalogue; its coverage here is empirical, not a device
specification. A single match measures a format, not a decode. Octets zero
and one are unprotected. Neither contributes to the distinct packet key.

Noise bound for the shipped rule, assuming independent fair sliced bits per
candidate (not a guarantee for interference): in a window of N samples at fs,
at most N * 30000 / (270 * fs) disjoint active runs get one clock and polarity
each. Count all nine sync positions, including non-byte alignments. For each,
the first 59 transitions allow up to three misses, then require 16 exact sync
bits, one of two lengths and, for agreement, eight check bits. Union bound
per run for agreement (multiply by 256 for framing alone):
9 * (1 + 59 + 1711 + 32509) / 2**59 * 2 / 2**32. Sum over all windows,
including overlaps, channels and both readers. No independence between runs
or repeats is assumed.
"""

from __future__ import annotations

import re
import tomllib
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field

import numpy as np
from numpy.typing import NDArray
from scipy import ndimage, signal, stats

from airsweeper.channel import percentile
from airsweeper.model import Certainty


def _maxim_dow(data: bytes) -> int:
    # Reflected 0x31, zero initial value and no final XOR. Keep the packet
    # reader independent of the separately fingerprinted SRD detector.
    value = 0
    for octet in data:
        value ^= octet
        for _ in range(8):
            value = (value >> 1) ^ (0x8C if value & 1 else 0)
    return value


class PacketTrials:
    """Distinct trials across all channels of one offline recording, never persisted."""

    def __init__(self) -> None:
        self._seen: set[bytes] = set()
        self.matches = 0
        self.complete = True
        self._matched_channels: set[int] = set()
        self.below_rate: Counter[int] = Counter()

    @property
    def total(self) -> int:
        return len(self._seen)

    def confirmed_channels(self) -> set[int]:
        """Decide once after all channels. A failure alone cannot name a channel."""
        if (
            self.complete
            and self.matches
            and stats.binom.sf(self.matches - 1, self.total, 1 / 256) < 1e-6
        ):
            return self._matched_channels.copy()
        return set()

    def count_crc(self, checked: bytes, channel_id: int, agrees: bool) -> None:
        """Count complete protected suffixes, conservatively crediting at most eight CRC bits."""
        if agrees:
            self._matched_channels.add(channel_id)
        # Include the received check itself: different guesses for the same
        # body are different trials, not a free retry until one agrees.
        if checked not in self._seen:
            self._seen.add(checked)
            self.matches += int(agrees)


@dataclass(frozen=True, slots=True)
class FskGate:
    """One clock and polarity per burst, with an exact marker after alternating symbols."""

    baud: int
    deviation_hz: tuple[int, int]
    max_offset_hz: int
    burst_symbols: tuple[int, int]
    preamble_symbols: tuple[int, int]
    missed_transitions: int
    sync: bytes

    def supports_rate(self, fs: int) -> bool:
        return 3 * fs >= 10 * self.baud

    def payloads(
        self, x: NDArray[np.complex64], fs: int, *, count_symbols: bool = False
    ) -> Iterator[tuple[int, float, NDArray[np.bool_]]]:
        """Yield start, offset and private post-sync chips for one bounded window."""
        step = fs / self.baud
        shortest, longest = self.burst_symbols
        first, last = self.preamble_symbols
        marker = np.unpackbits(np.frombuffer(self.sync, dtype=np.uint8)).tobytes()
        if not self.supports_rate(fs) or len(x) < shortest * step:
            return
        # Empirical filter, power and clock choices for this family, in symbol units.
        taps = signal.firwin(round(4 * step) | 1, 1.5 * self.baud, fs=fs).astype("f4")
        y = signal.fftconvolve(x, taps, mode="same")
        smooth = round(3 * step)
        power = ndimage.uniform_filter1d(abs(y) ** 2, smooth)
        # Version one measures the filtered run. Local version two bounds the
        # recovered symbols instead: allow for both filters at the coarse gate,
        # and do not assume a tenth of a tightly cropped clip is background.
        margin = len(taps) + smooth if count_symbols else 0
        floor = percentile(power, 1 if count_symbols else 10)
        active = ndimage.binary_closing(power > 8 * floor, iterations=round(2 * step))
        edges = np.flatnonzero(np.diff(np.r_[False, active, False])).reshape(-1, 2)
        for lo, hi in edges:
            if not shortest * step < hi - lo < longest * step + margin:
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
            if count_symbols and not shortest < len(z) < longest:
                continue
            if len(z) < self.preamble_symbols[0]:
                continue
            u = z[: self.preamble_symbols[0]]
            offset = float(np.mean(u))
            low, high = self.deviation_hz
            if abs(offset) > self.max_offset_hz or not low < np.mean(abs(u - offset)) < high:
                continue
            bits = z > offset
            pos = bits.tobytes().find(marker, first, last + len(marker))
            if (
                pos >= 0
                and np.count_nonzero(np.diff(bits[:pos])) >= pos - 1 - self.missed_transitions
            ):
                yield int(a), offset, bits[pos + len(marker) :]


@dataclass(frozen=True, slots=True)
class PacketSpec(FskGate):
    """Version one: an unsigned length and an optional empirical MAXIM-DOW check."""

    lengths: tuple[int, ...]
    tail_tolerance_bits: int
    crc: str | None = None
    certainty: Certainty = field(default=Certainty.MEASURED, init=False)

    def checked_bursts(
        self,
        x: NDArray[np.complex64],
        fs: int,
        *,
        trials: PacketTrials | None = None,
        channel_id: int = 0,
    ) -> Iterator[tuple[int, float, int, bytes | None, bytes | None]]:
        """Yield start, offset, size, frame bytes and payload bytes when the check passes."""
        if not self.supports_rate(fs):
            if trials is not None:
                trials.complete = False
                trials.below_rate[channel_id] += 1
            return
        for at, offset, bits in self.payloads(x, fs):
            if len(bits) < 8:
                continue
            declared = int(np.packbits(bits[:8])[0])
            end = (declared + 1) * 8
            if declared not in self.lengths or abs(len(bits) - end) > self.tail_tolerance_bits:
                continue
            frame = payload = None
            if self.crc is not None:
                if len(bits) >= end:
                    checked = np.packbits(bits[16:end], bitorder="big").tobytes()
                    agrees = _maxim_dow(checked[:-1]) == checked[-1]
                    if trials is not None:
                        trials.count_crc(checked, channel_id, agrees)
                    if agrees:
                        frame = np.packbits(bits[:end], bitorder="big").tobytes()
                        payload = checked[:-1]
                # Report the nearest duration, even for an incomplete terminal octet.
                size = min(self.lengths, key=lambda length: abs(len(bits) - 8 * (length + 1)))
            else:
                size = declared
            yield at, offset, size, frame, payload

    def bursts(
        self,
        x: NDArray[np.complex64],
        fs: int,
        *,
        trials: PacketTrials | None = None,
        channel_id: int = 0,
    ) -> Iterator[tuple[int, float, int]]:
        """Yield start, offset and size. Exhaust the iterator to count every trial."""
        for at, offset, size, _, _ in self.checked_bursts(
            x, fs, trials=trials, channel_id=channel_id
        ):
            yield at, offset, size


def _number(value: object, key: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{key} needs an integer in {minimum}..{maximum}")
    return value


def parse_gate(data: dict) -> FskGate:
    """Consume the shared physical bounds and sync from a TOML table."""

    def number(key: str, minimum: int, maximum: int) -> int:
        return _number(data.pop(key, None), key, minimum, maximum)

    def bounds(key: str, minimum: int, maximum: int) -> tuple[int, int]:
        values = data.pop(key, None)
        if not isinstance(values, list) or len(values) != 2:
            raise ValueError(f"{key} needs two bounds")
        lo = _number(values[0], key, minimum, maximum - 1)
        return lo, _number(values[1], key, lo + 1, maximum)

    baud = number("baud", 100, 1_000_000)
    deviation = bounds("deviation_hz", 1, baud)
    offset = number("max_offset_hz", 0, baud)
    burst = bounds("burst_symbols", 1, 4096)
    preamble = bounds("preamble_symbols", 16, 1024)
    misses = number("missed_transitions", 0, preamble[0] // 4)
    marker = data.pop("sync", None)
    if not isinstance(marker, str) or not re.fullmatch(r"(?:[0-9a-fA-F]{2}){2,16}", marker):
        raise ValueError("sync needs 2 to 16 hexadecimal octets")
    return FskGate(baud, deviation, offset, burst, preamble, misses, bytes.fromhex(marker))


def parse_packet_spec(text: str) -> PacketSpec:
    """Compile a version-one rule for the viewer, sweep or listen reader."""
    data = tomllib.loads(text)
    _number(data.pop("version", None), "version", 1, 1)
    if data.pop("format", None) != "2-fsk-length-u8":
        raise ValueError("expected format 2-fsk-length-u8")
    gate = parse_gate(data)
    sizes = data.pop("lengths", None)
    if not isinstance(sizes, list) or not 1 <= len(sizes) <= 255:
        raise ValueError("lengths needs a list of payload sizes")
    lengths = tuple(_number(size, "lengths", 1, 255) for size in sizes)
    tolerance = _number(data.pop("tail_tolerance_bits", None), "tail_tolerance_bits", 0, 7)
    crc = data.pop("crc", None)
    if crc is not None and (crc != "CRC-8/MAXIM-DOW" or min(lengths) < 3):
        raise ValueError("crc requires CRC-8/MAXIM-DOW and lengths of at least three")
    if data:
        raise ValueError(f"unknown packet spec key: {next(iter(data))}")
    burst, preamble = gate.burst_symbols, gate.preamble_symbols
    for size in lengths:
        symbols = (len(gate.sync) + 1 + size) * 8
        if not burst[0] < preamble[0] + symbols <= preamble[1] + symbols < burst[1]:
            raise ValueError("burst_symbols must contain every allowed frame length")
    return PacketSpec(
        gate.baud,
        gate.deviation_hz,
        gate.max_offset_hz,
        burst,
        preamble,
        gate.missed_transitions,
        gate.sync,
        lengths,
        tolerance,
        crc,
    )
