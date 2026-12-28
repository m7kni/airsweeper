"""Measured pulse and FSK formats without a published standard or a verified checksum.

The row lengths and high, short, long and separator times in _FORMATS are empirical
(microseconds). For comparison rtl_433 src/devices/nexus.c describes similar 36-bit
PPM timing. Timing alone cannot establish Nexus identity. The 24-bit variant and
both FSK formats have no confirmed public match.

The measured fast FSK layout has about 64 alternating symbols at 30 kbaud, roughly
19 kHz deviation, a 2DD4 marker and a length of 25 or 28 octets. Its terminal
CRC-8/MAXIM-DOW agreement is empirical (see packet_spec). For a complete channel
only, test all distinct trials once against independent uniform terminal bytes.
A tail probability below one in a million supports the format, not an identity.
The measured slow layout has a 5 kbaud clock, roughly 4.6 kHz tone separation,
bursts near 32 and 14 ms starting 39 ms apart and a half-second repeat.
All tolerances, repeat minima, clock search bounds, confidence scores, filter
settings, sampling rates, analysis windows and power gates are detector choices.
None is a protocol requirement.

No fixed radio channel, device identity, transmitted row or payload enters the result.
"""

from __future__ import annotations

import math
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from importlib.resources import files
from itertools import pairwise
from typing import Literal

import numpy as np
from numpy.typing import NDArray
from scipy import ndimage, signal, stats

from airsweeper.channel import Channel, percentile
from airsweeper.detectors.base import Context
from airsweeper.model import Candidate, Certainty, Evidence, Fact
from airsweeper.packet_spec import PacketTrials, parse_packet_spec

type IQ = NDArray[np.complex64]


@dataclass(frozen=True)
class _Format:
    bits: int
    high: int
    short: int
    long: int
    separator: int
    tolerance: int


_FORMATS = (_Format(36, 490, 980, 1950, 3900, 180), _Format(24, 240, 278, 636, 1820, 85))


def _rows(starts: NDArray, ends: NDArray, fs: int, fmt: _Format) -> Iterator[tuple[int, int]]:
    high = (ends - starts) * (1e6 / fs)
    gap = (starts[1:] - ends[:-1]) * (1e6 / fs)
    n = fmt.bits
    sep = np.flatnonzero(abs(gap - fmt.separator) < fmt.separator * 0.23)
    # A cut can begin on the first data pulse or end on the last separator
    # pulse, before the gap itself. Neither end needs a preceding full row.
    previous = np.empty(0, bool)
    first = 0
    last = None
    copies = 0
    for j in np.r_[sep, len(gap)]:
        i = j - n
        if i < 0:
            continue
        g = gap[i:j]
        if np.any(abs(high[i : j + 1] - fmt.high) > fmt.high * 0.36):
            continue
        if np.any(np.minimum(abs(g - fmt.short), abs(g - fmt.long)) > fmt.tolerance):
            continue
        bits = g > (fmt.short + fmt.long) / 2
        if bits.all() or not bits.any():
            continue
        if last is not None and i == last + 1 and np.array_equal(previous, bits):
            copies += 1
        else:
            first = i
            copies = 1
        previous, last = bits, j
        if copies == 3:
            yield starts[first], ends[j]


def _ppm_taps(fs: int) -> NDArray[np.float32]:
    return signal.firwin(max(9, round(fs / 4000)) | 1, min(24_000, 0.44 * fs), fs=fs).astype(
        np.float32
    )


def _ppm_bursts(
    x: IQ, fs: int, taps: NDArray[np.float32], *, first_per_format: bool = False
) -> Iterator[tuple[int, int, int]]:
    """Yield sample starts, row sizes and carrier offsets in Hz, grouped by format."""
    if x.size < 0.035 * fs:
        return
    y = signal.fftconvolve(x, taps, mode="same")
    power = ndimage.uniform_filter1d(abs(y) ** 2, max(1, round(52e-6 * fs)))
    low, high = np.percentile(power, [8, 99.6])
    if high <= 7 * low:
        return
    mask = power > low + 0.31 * (high - low)
    mask = ndimage.binary_closing(mask, iterations=max(1, round(14e-6 * fs)))
    edges = np.flatnonzero(np.diff(np.r_[False, mask, False])).reshape(-1, 2)
    edges = edges[np.diff(edges, axis=1)[:, 0] >= 44e-6 * fs]
    starts, ends = edges.T
    for fmt in _FORMATS:
        for a, b in _rows(starts, ends, fs, fmt):
            # Reject traces that survive the filter only through leakage.
            z = y[a:b]
            if np.vdot(z, z).real < 0.10 * np.vdot(x[a:b], x[a:b]).real:
                continue
            offset = np.angle(np.vdot(z[:-1], z[1:])) * fs / (2 * np.pi)
            yield int(a), fmt.bits, round(float(offset))
            if first_per_format:
                break


_SHIPPED_LENGTH_FSK = parse_packet_spec(
    files("airsweeper").joinpath("data/packets/fsk-length-30k.toml").read_text(encoding="utf-8")
)
LENGTH_FSK = _SHIPPED_LENGTH_FSK


def _whole_channel(subject: Channel, context: Context) -> bool:
    # The channeliser may keep only a time budget from a long recording.
    # Neither a missing interval nor a prefix is a complete set of trials.
    return (
        context.whole_recording
        and len(subject.times) == 1
        and subject.times[0].start == 0
        and subject.times[0].stop == context.seconds
        and subject.iq.size == round(context.seconds * subject.rate_hz)
    )


RATE = 25000


def _clock(d: NDArray) -> bool:
    # Score the coherence of zero crossings without assuming the data or sync.
    lo, hi = np.percentile(d, (15, 85))
    if not 2850 < hi - lo < 6800:
        return False
    offset = (lo + hi) / 2
    state = ndimage.median_filter(ndimage.uniform_filter1d(d, 3) > offset, 3)
    edges = np.flatnonzero(np.diff(state))
    if len(edges) < len(d) / 24:
        return False
    rates = np.arange(4940, 5061, 5)
    score = abs(np.exp(2j * np.pi / RATE * rates[:, None] * edges).mean(1))
    return bool(score.max() >= 0.36)


def _bursts(iq: IQ, fs: int) -> Iterator[tuple[int, int]]:
    """Yield clock-qualified starts and durations in milliseconds within one piece."""
    x = np.asarray(iq, np.complex64)
    if fs < 16000 or len(x) < 0.010 * fs:
        return
    if int(fs) != RATE:
        g = math.gcd(RATE, int(fs))
        x = signal.resample_poly(x, RATE // g, int(fs) // g)
    x = signal.oaconvolve(x, signal.firwin(91, 6000, fs=RATE).astype(np.float32), mode="same")
    power = (abs(x[: len(x) // 25 * 25]) ** 2).reshape(-1, 25).mean(1)
    # Keep filter ringing out of the burst edges when the quiet interval is silent.
    threshold = max(3.2 * percentile(power, 15), 0.005 * percentile(power, 99))
    active = np.flatnonzero(power > threshold)
    if not len(active):
        return
    for block in np.split(active, np.flatnonzero(np.diff(active) > 3) + 1):
        start, stop = int(block[0]), int(block[-1]) + 1
        duration = stop - start
        if not (10 <= duration <= 18 or 28 <= duration <= 37):
            continue
        y = x[(start + 1) * 25 : (stop - 1) * 25]
        if _clock(np.angle(y[1:] * y[:-1].conj()) * (RATE / (2 * np.pi))):
            yield start, duration


def _pairs(bursts: list[tuple[int, int]]) -> Iterator[str]:
    """Match pairs in recording time, including gaps between retained pieces."""
    bursts.sort()
    pairs = [
        p for p, q in pairwise(bursts) if p[1] >= 28 and q[1] <= 18 and 36 <= q[0] - p[0] <= 42
    ]
    for i, (t, _) in enumerate(pairs):
        for other, _ in pairs[i + 1 : i + 9]:
            dt = other - t
            cycles = round(dt / 500)
            if 1 <= cycles <= 8 and abs(dt - 500 * cycles) <= 3 + 5 * cycles:
                yield "fsk-pairs"
                return


class BurstFormats:
    name = "burst-formats"
    version = 5
    types = ("ppm-24", "ppm-36", "fsk-pairs", "fsk-length-30k")
    scope: Literal["channel"] = "channel"
    needs = ()
    facts: Mapping[str, Fact] = {}

    def wants(self, candidate: Candidate) -> bool:
        return candidate.width_hz <= 140_000 and candidate.on_air_s >= 0.008

    @staticmethod
    def length_rate(candidate: Candidate) -> int:
        """Allow a split tone when its time span could contain the short burst."""
        # A burst lasts 9 to 12 ms. Allow two coarse survey rows on each
        # edge, but do not widen long narrow carriers or slow pulse trains.
        if candidate.width_hz >= 50_000 or any(
            0.005 <= s.seconds <= 0.020 for s in candidate.spans
        ):
            return LENGTH_FSK.minimum_rate_hz
        return 0

    def examine(self, subject: Channel, context: Context) -> Iterator[Evidence]:
        rate = subject.rate_hz
        taps = _ppm_taps(rate) if rate >= 20_000 and subject.candidate.width_hz <= 50_000 else None
        found: set[str] = set()
        bursts: list[tuple[int, int]] = []
        for piece, span in zip(subject.pieces, subject.times, strict=True):
            x = subject.iq[piece]
            if rate <= 100_000:
                origin = round(span.start * 1000)
                bursts.extend((origin + t, duration) for t, duration in _bursts(x, rate))
            if taps is not None:
                for start in range(0, len(x), rate):
                    window = x[start : start + round(rate * 1.32)]
                    for _, bits, _ in _ppm_bursts(window, rate, taps, first_per_format=True):
                        found.add(f"ppm-{bits}")

        # The slow formats keep the original samples. Use only one view for
        # the length rule, including when counting failures across windows.
        fast = subject
        if subject.faster is not None and rate < self.length_rate(subject.candidate):
            fast = subject.faster
        trials = (
            PacketTrials()
            if LENGTH_FSK == _SHIPPED_LENGTH_FSK and _whole_channel(fast, context)
            else None
        )
        rate = fast.rate_hz
        for piece in fast.pieces if rate >= LENGTH_FSK.minimum_rate_hz else ():
            x = fast.iq[piece]
            for start in range(0, len(x), rate):
                window = x[start : start + round(rate * 1.32)]
                for _ in LENGTH_FSK.bursts(window, rate, trials=trials):
                    found.add("fsk-length-30k")
                    if trials is None:
                        break
        found.update(_pairs(bursts))
        for key in sorted(found):
            certainty = Certainty.MEASURED
            # Test once, after the last window. Later failed checks can undo
            # what would have been a convincing result on a prefix alone.
            if (
                key == "fsk-length-30k"
                and trials is not None
                and stats.binom.sf(trials.matches - 1, trials.total, 1 / 256) < 1e-6
            ):
                certainty = Certainty.DECODED
            yield Evidence(key, certainty, 0.8, {})


DETECTORS = (BurstFormats(),)
