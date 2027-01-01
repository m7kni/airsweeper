"""Measured pulse and FSK formats without a published standard or a verified checksum.

The row lengths and high, short, long and separator times in _FORMATS are empirical
(microseconds). For comparison rtl_433 src/devices/nexus.c describes similar 36-bit
PPM timing. Timing alone cannot establish Nexus identity. The 24-bit variant and
both FSK formats have no confirmed public match.

The measured fast FSK layout has about 64 alternating symbols at 30 kbaud, roughly
19 kHz deviation, a 2DD4 marker and a length of 25 or 28 octets. Only a whole
recording can support its empirical CRC-8/MAXIM-DOW check (see packet_spec).
The measured slow layout has a 5 kbaud clock, roughly 4.6 kHz tone separation,
bursts near 32 and 14 ms starting 39 ms apart and a half-second repeat.
All tolerances, repeat minima,
clock search bounds, confidence scores, filter settings, sampling rates, analysis
windows and power gates are detector choices. None is a protocol requirement.

No fixed radio channel, device identity, transmitted row or payload enters the result.
"""

from __future__ import annotations

import math
import tomllib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files
from itertools import pairwise
from typing import Literal

import numpy as np
from numpy.typing import NDArray
from scipy import fft, ndimage, signal

from airsweeper.channel import Channel, percentile
from airsweeper.detectors.base import Context
from airsweeper.model import Candidate, Certainty, Evidence, Fact
from airsweeper.packet_spec import parse_packet_spec

type IQ = NDArray[np.complex64]


@dataclass(frozen=True)
class PulseRule:
    """A bounded train of equal pulse-gap rows. Durations are in microseconds."""

    bits: int
    repeats: int
    high: int
    short: int
    long: int
    separator: int
    tolerance: int

    def __post_init__(self) -> None:
        times = (self.high, self.short, self.long, self.separator, self.tolerance)
        if any(type(v) is not int for v in (*times, self.bits, self.repeats)):
            raise ValueError("pulse parameters must be integers")
        if not 8 <= self.bits <= 128 or not 2 <= self.repeats <= 32:
            raise ValueError("expected 8..128 bits and 2..32 repeats")
        if not (
            100 <= self.high <= 5000
            and 1 <= self.tolerance < self.short
            and 100 <= self.short < self.short + 2 * self.tolerance < self.long
            and self.long + self.tolerance < 0.77 * self.separator <= 7700
        ):
            raise ValueError("invalid or overlapping pulse timings")

    def supports_rate(self, fs: int) -> bool:
        return fs <= 4_000_000 and fs * min(self.high, self.short) >= 4_000_000

    def trains(self, x: IQ, fs: int) -> Iterator[tuple[int, int, int]]:
        """Read a centred clip with the same row and repetition tests as the sweep."""
        # As in _rows, each non-constant row needs at least one long gap.
        # Only the last stop pulse may be clipped. No trailing separator is needed.
        high = 0.64 * self.high
        row = self.bits * (high + self.short - self.tolerance) + (self.long - self.short)
        between = high + 0.77 * self.separator
        minimum_us = self.repeats * row + (self.repeats - 1) * between + 0.30 * self.high
        minimum_s = minimum_us * 1e-6
        if not self.supports_rate(fs) or x.size < minimum_s * fs:
            return
        if fs >= 20_000:
            hits = _ppm_bursts(x, fs, _ppm_taps(fs), formats=(self,), minimum_s=minimum_s)
            if (first := next(hits, None)) is not None:
                yield first
                yield from hits
                return
        # A centred clip can be below the carrier filters' sample rate, or
        # too sparse to register in their fixed percentiles. Retry directly
        # on the envelope with thresholds from half a minimum train.
        scale = 50 * self.bits * self.repeats * fs * 1e-6 / x.size
        power = abs(x) ** 2
        low, top = np.percentile(
            power, [min(8, scale * (self.short - self.tolerance)), 100 - min(0.4, scale * high)]
        )
        if top <= 7 * low:
            return
        mask = power > low + 0.31 * (top - low)
        edges = np.flatnonzero(np.diff(mask, prepend=False, append=False)).reshape(-1, 2)
        edges = edges[edges[:, 1] - edges[:, 0] >= 0.30 * self.high * fs * 1e-6]
        for a, b, _ in _rows(*edges.T, fs, self):
            offset = round(float(np.angle(np.vdot(x[a : b - 1], x[a + 1 : b])) * fs / (2 * np.pi)))
            if abs(offset) <= min(_PPM_MAX_OFFSET_HZ + 1_000, 0.44 * fs):
                yield a, self.bits, offset


def _ppm_format(bits: int) -> PulseRule:
    path = files("airsweeper").joinpath(f"data/packets/ppm-{bits}.toml")
    return PulseRule(**tomllib.loads(path.read_text(encoding="utf-8")))


_FORMATS = (_ppm_format(36), _ppm_format(24))


_PPM_MAX_OFFSET_HZ = 24_000
_PPM_CUTOFF_HZ = 5_000
_PPM_TRANSITION_HZ = 1_500
_PPM_CARRIER_SEP_HZ = 6_000
_PPM_MAX_CARRIERS = 3


def _rows(
    starts: NDArray, ends: NDArray, fs: float, fmt: PulseRule
) -> Iterator[tuple[int, int, NDArray[np.bool_]]]:
    if starts.size < fmt.bits + 1:
        return
    high = (ends - starts) * (1e6 / fs)
    gap = (starts[1:] - ends[:-1]) * (1e6 / fs)
    n = fmt.bits
    # Any gap above the lower separator bound can end a row: a separator gap
    # continues a train, while a longer silence (or the cut end) finishes it.
    ends_at = np.r_[np.flatnonzero(gap > fmt.separator * 0.77), len(gap)]
    previous = np.empty(0, bool)
    first = 0
    last: int | None = None
    copies = 0
    end_index = 0
    for j_raw in ends_at:
        j = int(j_raw)
        i = j - n
        if i < 0:
            continue
        is_sep = j < len(gap) and gap[j] < fmt.separator * 1.23
        g = gap[i:j]
        if np.any(np.abs(high[i:j] - fmt.high) > fmt.high * 0.36):
            continue
        # Only a train-ending stop pulse may be cut short; interior pulses stay strict.
        min_stop = fmt.high * (0.64 if is_sep else 0.30)
        if not min_stop <= high[j] <= fmt.high * 1.36:
            continue
        if np.any(np.minimum(np.abs(g - fmt.short), np.abs(g - fmt.long)) > fmt.tolerance):
            continue
        bits = g > (fmt.short + fmt.long) / 2
        if bits.all() or not bits.any():
            continue
        if last is not None and i == last + 1 and np.array_equal(previous, bits):
            copies += 1
        else:
            if copies >= fmt.repeats:
                yield int(starts[first]), int(ends[end_index]), previous.copy()
            first = i
            copies = 1
        previous = bits
        end_index = j
        last = j if is_sep else None
    if copies >= fmt.repeats:
        yield int(starts[first]), int(ends[end_index]), previous.copy()


def _ppm_taps(fs: int) -> NDArray[np.float32]:
    """Return the ~4 ms Hann window used to locate narrowband PPM carriers."""
    n = 1 << round(math.log2(max(64, fs / 250)))
    return np.hanning(n).astype(np.float32)


def _ppm_carriers(x: IQ, fs: int, win: NDArray[np.float32]) -> list[float]:
    nperseg = win.size
    n_blocks = x.size // nperseg
    if n_blocks < 4:
        return [0.0]
    blocks = x[: n_blocks * nperseg].reshape(n_blocks, nperseg)
    spec = np.asarray(fft.fft(blocks * win, axis=1), dtype=np.complex64)
    power = spec.real * spec.real + spec.imag * spec.imag
    freqs = fft.fftfreq(nperseg, d=1.0 / fs)
    mask = np.abs(freqs) <= min(_PPM_MAX_OFFSET_HZ, 0.42 * fs)
    f_sub = freqs[mask]
    p_sub = power[:, mask]
    order = np.argsort(f_sub)
    f_sub = f_sub[order]
    p_sm = ndimage.uniform_filter1d(p_sub[:, order], 3, axis=1)
    p85, p99 = np.percentile(p_sm, [85, 99], axis=0)
    m85 = float(np.median(p85)) + 1e-30
    m99 = float(np.median(p99)) + 1e-30
    carriers: list[float] = []
    for score, thresh in ((p85, 2.2 * m85), (p99, 2.8 * m99)):
        for idx in np.argsort(score)[::-1]:
            if score[idx] < thresh:
                break
            fc = float(f_sub[idx])
            if all(abs(fc - prev) >= _PPM_CARRIER_SEP_HZ for prev in carriers):
                carriers.append(fc)
                if len(carriers) >= _PPM_MAX_CARRIERS:
                    return carriers
    return carriers


@lru_cache(maxsize=2)
def _ppm_passband(
    n_fft: int, fs: int, cutoff_hz: float, target_dec: int
) -> tuple[NDArray[np.float32], int]:
    """Keep the narrow and wide responses for successive equal-sized windows."""
    half_tr = max(_PPM_TRANSITION_HZ, 0.30 * cutoff_hz) * 0.5
    f_lo = max(0.0, cutoff_hz - half_tr)
    f_hi = min(0.49 * fs, cutoff_hz + half_tr)
    k_hi = min(math.ceil(f_hi * n_fft / fs), n_fft // 2 - 1)
    ks = np.arange(-k_hi, k_hi + 1)
    f_abs = np.abs(ks) * (fs / n_fft)
    gain = np.ones(ks.size, dtype=np.float32)
    in_tr = (f_abs > f_lo) & (f_abs < f_hi)
    gain[in_tr] = 0.5 * (1.0 + np.cos(np.pi * (f_abs[in_tr] - f_lo) / (f_hi - f_lo)))
    gain[f_abs >= f_hi] = 0.0
    dec = target_dec
    while dec > 1 and (n_fft % dec != 0 or k_hi >= (n_fft // dec) // 2):
        dec //= 2
    gain /= dec
    gain.flags.writeable = False
    return gain, dec


def _ppm_slice(
    spectrum: NDArray[np.complex64],
    length: int,
    fs: int,
    shift_hz: float,
    cutoff_hz: float,
    target_dec: int,
) -> tuple[IQ, float, int]:
    n_fft = spectrum.size
    k_shift = round(shift_hz * n_fft / fs)
    gain, dec = _ppm_passband(n_fft, fs, cutoff_hz, target_dec)
    k_hi = gain.size // 2
    excess = abs(k_shift) + k_hi - n_fft // 2
    if excess > 0:
        gain = gain.copy()
        if k_shift < 0:
            gain[:excess] = 0
        else:
            gain[-excess:] = 0

    # Read consecutive bins, wrapping only where the passband crosses DC.
    start = (k_shift - k_hi) % n_fft
    stop = start + gain.size
    bins = spectrum[start:stop]
    if stop > n_fft:
        bins = np.concatenate((bins, spectrum[: stop - n_fft]))
    filtered = bins * gain
    sliced = np.zeros(n_fft // dec, dtype=np.complex64)
    sliced[: k_hi + 1] = filtered[k_hi:]
    sliced[sliced.size - k_hi :] = filtered[:k_hi]
    y = np.asarray(fft.ifft(sliced)[: length // dec], dtype=np.complex64)
    return y, fs / dec, dec


def _ppm_detect(
    x: IQ,
    y: IQ,
    fs_y: float,
    dec: int,
    shift_hz: float,
    leakage_min: float,
    max_offset: float,
    formats: tuple[PulseRule, ...],
) -> list[tuple[int, int, int, int, NDArray[np.bool_]]]:
    # At 25 kS/s 52 us rounds to one sample, which leaves single noise peaks in the
    # envelope. Two samples average most of them out. Three would widen the 240 us pulses too much.
    size = max(2, round(52e-6 * fs_y))
    power = ndimage.uniform_filter1d(y.real * y.real + y.imag * y.imag, size)
    low, high = np.percentile(power, [8, 99.6])
    if high <= 7 * low:
        return []
    mask = power > low + 0.31 * (high - low)
    mask = ndimage.binary_closing(mask, iterations=max(1, round(14e-6 * fs_y)))
    edges = np.flatnonzero(np.diff(np.r_[False, mask, False])).reshape(-1, 2)
    edges = edges[np.diff(edges, axis=1)[:, 0] >= 44e-6 * fs_y]
    if not edges.size:
        return []
    starts, ends = edges.T
    found: list[tuple[int, int, int, int, NDArray[np.bool_]]] = []
    for fmt in formats:
        for a, b, word in _rows(starts, ends, fs_y, fmt):
            z = y[a:b]
            a_x, b_x = a * dec, min(x.size, b * dec)
            # Reject traces that survive the filter only through leakage.
            if float(np.vdot(z, z).real) * dec < leakage_min * float(
                np.vdot(x[a_x:b_x], x[a_x:b_x]).real
            ):
                continue
            offset = round(shift_hz + float(np.angle(np.vdot(z[:-1], z[1:])) * fs_y / (2 * np.pi)))
            if abs(offset) > max_offset:
                continue
            found.append((a_x, b_x, fmt.bits, offset, word))
    return found


def _ppm_word_bursts(
    x: IQ,
    fs: int,
    taps: NDArray[np.float32],
    *,
    first_per_format: bool = False,
    formats: tuple[PulseRule, ...] = _FORMATS,
    minimum_s: float = 0.035,
) -> Iterator[tuple[int, int, int, NDArray[np.bool_]]]:
    """Yield sample starts, row sizes, carrier offsets in Hz and repeated words, grouped by format."""
    if x.size < minimum_s * fs:
        return
    carriers = _ppm_carriers(x, fs, taps)
    if not carriers:
        return
    dec = 2 if fs >= 200_000 else 1
    n_fft = dec * fft.next_fast_len((x.size + dec - 1) // dec)
    spectrum = np.asarray(fft.fft(x, n=n_fft), dtype=np.complex64)
    max_offset = min(_PPM_MAX_OFFSET_HZ + 1_000, 0.44 * fs)
    hits: list[tuple[int, int, int, int, NDArray[np.bool_]]] = []
    # Each carrier first, then the wide passband for bursts that drift past 5 kHz.
    # A train in one passband must not hide a different one in another.
    passes = [(carrier, float(_PPM_CUTOFF_HZ), 1e-5) for carrier in carriers]
    passes.append((0.0, min(float(_PPM_MAX_OFFSET_HZ), 0.44 * fs), 0.10))
    for shift, cutoff, leakage in passes:
        seen = {hit[2] for hit in hits} if first_per_format else set()
        remaining = tuple(fmt for fmt in formats if fmt.bits not in seen)
        if not remaining:
            break
        y, fs_y, used_dec = _ppm_slice(spectrum, x.size, fs, shift, cutoff, dec)
        for hit in _ppm_detect(x, y, fs_y, used_dec, shift, leakage, max_offset, remaining):
            if not any(old[2] == hit[2] and hit[0] < old[1] and hit[1] > old[0] for old in hits):
                hits.append(hit)
    hits.sort(key=lambda hit: hit[0])
    for fmt in formats:
        for start, _, bits, offset, word in hits:
            if bits == fmt.bits:
                yield start, bits, offset, word
                if first_per_format:
                    break


def _ppm_bursts(
    x: IQ,
    fs: int,
    taps: NDArray[np.float32],
    *,
    first_per_format: bool = False,
    formats: tuple[PulseRule, ...] = _FORMATS,
    minimum_s: float = 0.035,
) -> Iterator[tuple[int, int, int]]:
    """Yield sample starts, row sizes and carrier offsets in Hz, grouped by format."""
    for start, bits, offset, _ in _ppm_word_bursts(
        x,
        fs,
        taps,
        first_per_format=first_per_format,
        formats=formats,
        minimum_s=minimum_s,
    ):
        yield start, bits, offset


LENGTH_FORMAT = "fsk-length-30k"
LENGTH_FSK = parse_packet_spec(
    files("airsweeper").joinpath("data/packets/fsk-length-30k.toml").read_text(encoding="utf-8")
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
    types = ("ppm-24", "ppm-36", "fsk-pairs", LENGTH_FORMAT)
    scope: Literal["channel"] = "channel"
    needs = ()
    facts: Mapping[str, Fact] = {}

    def wants(self, candidate: Candidate) -> bool:
        return candidate.width_hz <= 140_000 and candidate.on_air_s >= 0.008

    def examine(self, subject: Channel, context: Context) -> Iterator[Evidence]:
        rate = subject.rate_hz
        taps = _ppm_taps(rate) if rate >= 20_000 and subject.candidate.width_hz <= 50_000 else None
        found: set[str] = set()
        trials = context.packet_trials
        # This detector also accepts narrow PPM channels. An undersampled
        # channel narrower than the minimum tone separation is not an FSK
        # trial. At a usable rate count every check, even on a narrow cut.
        if (
            not LENGTH_FSK.supports_rate(rate)
            and subject.candidate.width_hz < 2 * LENGTH_FSK.deviation_hz[0]
        ):
            trials = None
        # The channeliser keeps only whole output samples.
        if trials is not None and (
            len(subject.times) != 1
            or subject.times[0].start != 0
            or subject.times[0].stop != subject.iq.size / rate
            or subject.iq.size != int(context.seconds * rate)
        ):
            # A budgeted cut can omit failed checks. It cannot justify a decode.
            trials.complete = False
        bursts: list[tuple[int, int]] = []
        for piece, span in zip(subject.pieces, subject.times, strict=True):
            x = subject.iq[piece]
            if rate <= 100_000:
                origin = round(span.start * 1000)
                bursts.extend((origin + t, duration) for t, duration in _bursts(x, rate))
            for start in range(0, len(x), rate):
                window = x[start : start + round(rate * 1.32)]
                if taps is not None:
                    for _, bits, _ in _ppm_bursts(window, rate, taps, first_per_format=True):
                        found.add(f"ppm-{bits}")
                for _ in LENGTH_FSK.bursts(
                    window, rate, trials=trials, channel_id=subject.candidate.id
                ):
                    found.add(LENGTH_FORMAT)
                    if trials is None:
                        break
        found.update(_pairs(bursts))
        for format_id in sorted(found):
            yield Evidence(format_id, Certainty.MEASURED, 0.8, {})


DETECTORS = (BurstFormats(),)
