"""Bluetooth Low Energy primary advertising, LE 1M only.

Bluetooth Core 5.4, Vol 6, Part A §§2, 3 (2 MHz raster, GFSK at 1 Msym/s,
modulation index 0.45 to 0.55), Part B §§1.4, 2.1 (channel map, alternating
preamble and fixed advertising sync, least significant bit first). The rest
of a burst contributes only its duration. A prefix is not a checked packet.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterable, Iterator, Mapping
from typing import Literal

import numpy as np
from numpy.typing import NDArray
from scipy import signal

from airsweeper.candidates import MAX_SPANS, merge_spans
from airsweeper.detectors.base import Context, SliceSubject
from airsweeper.model import Candidate, Certainty, Evidence, Fact, Span, score_count
from airsweeper.stream_bank import Bank, Cut

_CHANNELS = {37: 2_402_000_000, 38: 2_426_000_000, 39: 2_480_000_000}
_RATE = 2_000_000
_PREFIX = np.array([-1, 1] * 4 + [1 if (0x8E89BED6 >> i) & 1 else -1 for i in range(32)])
_WINDOW_S = 0.5
_OVERLAP_S = 0.001
_CHUNK_S = 0.25
_MIN_S = 80e-6


def _matches(edge: NDArray[np.complex64]) -> bool:
    """Try quarter-symbol offsets near the rising edge, allowing carrier error."""
    iq = signal.resample_poly(edge, 2, 1)
    # Phase over a whole symbol gives its mean frequency. Gaussian shaping
    # reduces the swing on alternating bits, so estimate bias from both levels.
    hz = np.angle(iq[4:] * iq[:-4].conj()) * (1e6 / (2 * np.pi))
    window = 4 * (_PREFIX.size - 1) + 1
    trials = np.lib.stride_tricks.sliding_window_view(hz, window)[:, ::4]
    high = trials[:, _PREFIX > 0].mean(axis=1)
    low = trials[:, _PREFIX < 0].mean(axis=1)
    offset = (high + low) / 2
    swing = (high - low) / 2
    plausible = (np.abs(offset) <= 150_000) & (swing > 110_000) & (swing < 280_000)
    exact = ((trials - offset[:, None]) * _PREFIX > 0).all(axis=1)
    return bool(np.any(plausible & exact))


def _bursts(iq: NDArray[np.complex64]) -> tuple[tuple[Span, ...], float]:
    """Find short transmissions, which can be invisible in the averaged survey."""
    block = 16  # 8 microseconds
    power = (np.abs(iq[: iq.size // block * block]) ** 2).reshape(-1, block).mean(axis=1)
    floor = max(float(np.median(power)), 1e-20)
    hot = power > 3 * floor
    edges = np.flatnonzero(np.diff(hot, prepend=False, append=False))
    spans = []
    ratios = []
    for start, stop in edges.reshape(-1, 2):
        # Allow a partial power block at each end of an 80 to 376 us burst.
        if not 9 <= stop - start <= 49:
            continue
        a, b = int(start) * block, int(stop) * block
        if _matches(iq[max(0, a - block) : a + 7 * block]):
            spans.append(Span(a / _RATE, b / _RATE))
            ratios.append(float(power[start:stop].mean()) / floor - 1)
    return tuple(spans), 10 * float(np.log10(max(ratios, default=1)))


def _bounded(spans: list[Span]) -> tuple[Span, ...]:
    merged = merge_spans(spans, 0.0)
    if len(merged) <= MAX_SPANS:
        return tuple(merged)
    gaps = sorted(b.start - a.stop for a, b in itertools.pairwise(merged))
    cut = gaps[len(merged) - MAX_SPANS - 1]
    return tuple(merge_spans(merged, cut))


class _Scan:
    """One channel's bursts from bounded windows of the tuned stream."""

    __slots__ = ("pending", "samples", "snr", "spans", "start")

    def __init__(self) -> None:
        self.pending: list[NDArray[np.complex64]] = []
        self.samples = 0
        self.start: int | None = None
        self.spans: list[Span] = []
        self.snr = 0.0

    def add(self, row: NDArray[np.complex64], first: int) -> None:
        if self.start is None:
            self.start = first
        self.pending.append(row.copy())
        self.samples += row.size

    def _run(self, part: NDArray[np.complex64]) -> None:
        spans, snr = _bursts(part)
        if not spans:
            return
        offset = (self.start or 0) / _RATE
        self.spans.extend(Span(offset + span.start, offset + span.stop) for span in spans)
        self.snr = max(self.snr, snr)

    def _process(self, win: int, overlap: int) -> None:
        part = np.concatenate(self.pending)
        self._run(part[:win])
        rest = part[win - overlap :].copy()
        self.pending = [rest] if rest.size else []
        self.samples = rest.size
        self.start = (self.start or 0) + win - overlap

    def drain(self, *, full: bool, win: int, overlap: int, minimum: int) -> None:
        while self.samples >= win:
            self._process(win, overlap)
        if full and self.samples >= minimum:
            self._run(np.concatenate(self.pending))
            self.pending.clear()
            self.samples = 0
            self.start = None


def _chunks(subject: SliceSubject, seconds: float) -> Iterator[NDArray[np.complex64]]:
    at = 0.0
    while at < seconds:
        if not subject.checkpoint():
            return
        length = min(_CHUNK_S, seconds - at)
        block = subject.read(at, length)
        if not block.size:
            return
        yield block
        at += length


def _scan_bank(
    subject: SliceSubject,
    channels: list[tuple[int, int]],
    seconds: float,
) -> dict[int, _Scan]:
    survey = subject.survey
    cuts = [Cut(hz - survey.centre_hz, _RATE, _RATE) for _, hz in channels]
    bank = Bank(survey.rate_hz, cuts, budget=64 << 20)
    scans = [_Scan() for _ in channels]
    win = round(_WINDOW_S * _RATE)
    overlap = round(_OVERLAP_S * _RATE)
    minimum = round(_MIN_S * _RATE)
    stopped = False
    for batch in bank.stream(_chunks(subject, seconds)):
        if not subject.checkpoint():
            stopped = True
            break
        for row, cut in enumerate(batch.rows):
            scan = scans[cut]
            scan.add(batch.iq[row], batch.first)
            scan.drain(full=False, win=win, overlap=overlap, minimum=minimum)
    if not stopped:
        for scan in scans:
            scan.drain(full=True, win=win, overlap=overlap, minimum=minimum)
    return {channel: scans[index] for index, (channel, _) in enumerate(channels)}


def _scan_tune(subject: SliceSubject, hz: int, seconds: float) -> _Scan:
    scan = _Scan()
    at = 0.0
    while at < seconds:
        if not subject.checkpoint():
            break
        length = min(_WINDOW_S, seconds - at)
        if length < _MIN_S:
            break
        part = subject.tune(hz, _RATE, at, length, _RATE)
        base = round(at * _RATE)
        spans, snr = _bursts(part)
        if spans:
            scan.spans.extend(Span(base / _RATE + s.start, base / _RATE + s.stop) for s in spans)
            scan.snr = max(scan.snr, snr)
        if at + _WINDOW_S >= seconds:
            break
        at += _WINDOW_S - _OVERLAP_S
    return scan


class Advertising:
    name = "ble-adv"
    version = 2
    scope: Literal["slice"] = "slice"
    types = ("ble-adv",)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {"channel": Fact("", 37, 39)}

    def wants(self, candidate: Candidate) -> bool:
        return False  # Search the fixed channels independently of the survey peaks.

    def examine(self, subject: SliceSubject, context: Context) -> Iterable[Evidence]:
        seconds = context.seconds
        if seconds < _MIN_S:
            return
        channels = []
        for number, hz in _CHANNELS.items():
            if abs(hz - context.centre_hz) + _RATE / 2 <= context.rate_hz / 2:
                channels.append((number, hz))
        if not channels:
            return
        rate = subject.survey.rate_hz
        if 0 < rate <= 50_000_000 and rate % 1000 == 0:
            scans = _scan_bank(subject, channels, seconds)
        else:
            scans = {}
            for number, hz in channels:
                if not subject.checkpoint():
                    break
                scans[number] = _scan_tune(subject, hz, seconds)
        for number, hz in channels:
            scan = scans.get(number)
            if scan is None or not scan.spans:
                continue
            merged = merge_spans(scan.spans, 0.0)
            spans = _bounded(merged)
            # The 1 Msym/s emission occupies roughly half the 2 MHz channel.
            low, high = hz - 500_000, hz + 500_000
            survey = subject.survey
            bins = slice(survey.index(low), survey.index(high) + 1)
            candidate = Candidate(
                id=-1,
                low_hz=low,
                high_hz=high,
                centre_hz=hz,
                snr_db=scan.snr,
                peak_db=float(survey.max_db[bins].max()),
                duty=sum(s.seconds for s in merged) / context.seconds,
                spans=spans,
            )
            yield Evidence(
                "ble-adv",
                Certainty.MEASURED,
                score_count(len(spans), 1),
                {"channel": number},
                candidate,
            )


DETECTORS = (Advertising(),)
