"""Classic European DECT fixed part timing, ETSI EN 300 175-2 (physical layer).

Carriers F0 to F9, 1.152 Mbaud GFSK, a 10 ms frame and the 96-symbol P00
short packet. Check the envelope first. Compare only the public S field
(alternating preamble and fixed part synchronisation word), never the A field.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterator, Mapping
from typing import Literal

import numpy as np
from numpy.typing import NDArray
from scipy import ndimage

from airsweeper.candidates import MAX_SPANS, merge_spans
from airsweeper.detectors.base import Context, SliceSubject
from airsweeper.model import Candidate, Certainty, Evidence, Fact, Span
from airsweeper.stream_bank import Bank, Cut

SPACING = 1_728_000
SPS = 4
RATE = SPS * 1_152_000
FRAME = RATE // 100
PACKET = 96 * SPS
SYNC = np.array([1 if bit == "1" else -1 for bit in "10101010101010101110100110001010"])
type IQ = NDArray[np.complex64]
WINDOW_S = 0.5
OVERLAP_S = 0.05
CHUNK_S = 0.25
MIN_S = 0.021


def _sync(x: IQ, edge: int) -> int | None:
    # Try quarter-symbol phases within ten symbols of the power crossing.
    # A phase change over a symbol measures the signed deviation. Remove a
    # small tuning error, but require the swing of GFSK, not just its signs.
    starts = np.arange(edge - 10 * SPS, edge + 10 * SPS + 1)
    starts = starts[(starts >= 0) & (starts + PACKET <= len(x))]
    if not starts.size:
        return None
    at = starts[:, None] + SPS * np.arange(len(SYNC))
    phase = np.angle(x[at + SPS - 1] * x[at].conj())
    bias = phase.mean(axis=1, keepdims=True)
    signed = (phase - bias) * SYNC
    good = (abs(bias[:, 0]) < 0.45) & ((signed > 0).sum(axis=1) >= 30)
    score = np.where(good, signed.mean(axis=1), 0)
    best = score.argmax()
    return int(starts[best]) if 0.55 < score[best] < 1.5 else None


def _trains(x: IQ) -> list[tuple[list[int], float]]:
    power = ndimage.uniform_filter1d(abs(x) ** 2, 8 * SPS)
    floor = max(float(np.median(power)), 1e-15)
    # A strong packet rings past its edges after channel filtering. Use a
    # local threshold so the tails do not make it look like a long packet.
    peak = ndimage.maximum_filter1d(power, 2 * PACKET)
    active = power > np.maximum(3 * floor, floor + 0.2 * (peak - floor))
    edges = np.flatnonzero(np.diff(np.r_[False, active, False])).reshape(-1, 2)
    starts: list[int] = []
    for left, right in edges:
        # Allow for the smoothing window at each edge and transmitter ramps.
        if abs(right - left - PACKET) > 16 * SPS:
            continue
        start = _sync(x, left)
        if start is not None:
            starts.append(start)
    if not starts:
        return []
    starts.sort()
    at = np.asarray(starts)
    trains: list[tuple[list[int], float]] = []
    # Other time slots may be in use. Require three consecutive frames in
    # the same slot, within two symbols each way for clock error and noise.
    # Start only at the first frame of each slot so a later frame is not a
    # second copy of the same train, and keep every train in the window.
    for index, first in enumerate(starts):
        before = np.searchsorted(at, first - FRAME - 2 * SPS)
        after = np.searchsorted(at, first - FRAME + 2 * SPS, side="right")
        if after > before:
            continue
        train = [first]
        position = index
        while True:
            target = train[-1] + FRAME
            left = int(np.searchsorted(at, target - 2 * SPS))
            right = int(np.searchsorted(at, target + 2 * SPS, side="right"))
            if left >= right:
                break
            pick = left + int(np.argmin(np.abs(at[left:right] - target)))
            if pick <= position:
                break
            train.append(int(at[pick]))
            position = pick
        if len(train) >= 3:
            level = np.median([power[t + PACKET // 2] for t in train])
            trains.append((train, 10 * float(np.log10(max(level / floor - 1, 1e-3)))))
    return trains


def _bounded(spans: list[Span]) -> tuple[Span, ...]:
    """Keep every distinct packet, merging the closest gaps only when the list is very long."""
    merged = merge_spans(spans, 1e-5)
    if len(merged) <= MAX_SPANS:
        return tuple(merged)
    gaps = sorted(b.start - a.stop for a, b in itertools.pairwise(merged))
    cut = gaps[len(merged) - MAX_SPANS - 1]
    return tuple(merge_spans(merged, cut))


class _Scan:
    """One carrier's windows, fed from the shared bank in bounded pieces."""

    __slots__ = ("levels", "pending", "samples", "spans", "start")

    def __init__(self) -> None:
        self.pending: list[IQ] = []
        self.samples = 0
        self.start: int | None = None
        self.spans: list[Span] = []
        self.levels: list[float] = []

    def add(self, row: IQ, first: int) -> None:
        if self.start is None:
            self.start = first
        self.pending.append(row.copy())
        self.samples += row.size

    def _run(self, part: IQ) -> None:
        trains = _trains(part)
        if not trains:
            return
        base = self.start or 0
        for train, snr in trains:
            self.levels.append(snr)
            self.spans.extend(Span((base + t) / RATE, (base + t + PACKET) / RATE) for t in train)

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


def _chunks(subject: SliceSubject, seconds: float) -> Iterator[IQ]:
    at = 0.0
    while at < seconds:
        if not subject.checkpoint():
            return
        length = min(CHUNK_S, seconds - at)
        block = subject.read(at, length)
        if not block.size:
            return
        yield block
        at += length


def _scan_bank(
    subject: SliceSubject, carriers: list[tuple[int, int]], seconds: float
) -> dict[int, _Scan]:
    survey = subject.survey
    cuts = [Cut(hz - survey.centre_hz, SPACING, RATE) for _, hz in carriers]
    bank = Bank(survey.rate_hz, cuts, budget=64 << 20)
    scans = [_Scan() for _ in carriers]
    win = round(WINDOW_S * RATE)
    overlap = round(OVERLAP_S * RATE)
    minimum = round(MIN_S * RATE)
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
    return {carrier: scans[index] for index, (carrier, _) in enumerate(carriers)}


def _scan_tune(subject: SliceSubject, hz: int, seconds: float) -> _Scan:
    scan = _Scan()
    at = 0.0
    while at < seconds:
        if not subject.checkpoint():
            break
        length = min(WINDOW_S, seconds - at)
        if length < MIN_S:
            break
        part = subject.tune(hz, SPACING, at, length, RATE)
        base = round(at * RATE)
        for train, snr in _trains(part):
            scan.levels.append(snr)
            scan.spans.extend(Span((base + t) / RATE, (base + t + PACKET) / RATE) for t in train)
        if at + WINDOW_S >= seconds:
            break
        at += WINDOW_S - OVERLAP_S
    return scan


class Dect:
    name = "dect"
    version = 3
    scope: Literal["slice"] = "slice"
    types = ("dect",)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {"beacons": Fact(low=3)}

    def wants(self, candidate: Candidate) -> bool:
        return False  # shorter than a survey time bin and wider than a channel

    def examine(self, subject: SliceSubject, context: Context) -> Iterator[Evidence]:
        survey = subject.survey
        seconds = survey.seconds
        if seconds < MIN_S:
            return
        carriers = []
        for carrier in range(10):
            hz = 1_897_344_000 - carrier * SPACING
            if 2 * abs(hz - survey.centre_hz) + SPACING <= survey.usable_hz:
                carriers.append((carrier, hz))
        if not carriers:
            return
        rate = survey.rate_hz
        if 0 < rate <= 50_000_000 and rate % 1000 == 0:
            scans = _scan_bank(subject, carriers, seconds)
        else:
            scans = {}
            for carrier, hz in carriers:
                if not subject.checkpoint():
                    break
                scans[carrier] = _scan_tune(subject, hz, seconds)
        for carrier, hz in carriers:
            scan = scans.get(carrier)
            if scan is None or not scan.spans:
                continue
            unique = merge_spans(scan.spans, 1e-5)
            count = len(unique)
            spans = _bounded(unique)
            low, high = hz - SPACING // 2, hz + SPACING // 2
            peak = survey.max_db[survey.index(low) : survey.index(high) + 1].max()
            target = Candidate(
                -1,
                low,
                high,
                hz,
                float(np.median(scan.levels)),
                float(peak),
                count * PACKET / RATE / seconds,
                spans,
            )
            yield Evidence("dect", Certainty.MEASURED, 0.8, {"beacons": count}, target)


DETECTORS = (Dect(),)
