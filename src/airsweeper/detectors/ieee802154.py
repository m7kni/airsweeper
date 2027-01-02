"""Measure IEEE 802.15.4-2006 2450 MHz O-QPSK synchronisation only.

Clauses 6.1, 6.3 and 6.5: 5 MHz raster, 2 Mchip/s, eight zero symbols
then delimiter 0xA7, low nibble first. No inference about higher layers.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterator, Mapping
from typing import Literal

import numpy as np
from numpy.typing import NDArray

from airsweeper.candidates import MAX_SPANS, merge_spans
from airsweeper.detectors.base import Context, SliceSubject
from airsweeper.model import Candidate, Certainty, Evidence, Fact, Span
from airsweeper.stream_bank import Bank, Cut

RATE = 4_000_000
WIDTH = 2_000_000
REACH = 1_250_000  # include the detectable skirts outside the tuning filter
SYMBOL = 32 * 2
HEADER = 10 * SYMBOL
MAX_FRAME = HEADER + (1 + 127) * 2 * SYMBOL  # PHY length byte and up to 127 data bytes
MAX_FRAME_S = MAX_FRAME / RATE
WINDOW_S = 0.125
OVERLAP_S = 0.02
CHUNK_S = 0.125
MIN_S = 0.001


def _turns(word: int) -> NDArray[np.float32]:
    # Sample half-sines at their peaks: I,Q,I,Q,... . The signed quarter
    # turns between peaks remove the unknown phase of the receiver.
    signs = np.array([1 if bit == "1" else -1 for bit in f"{word:032b}"], np.float32)
    turns = signs[1:] * signs[:-1]
    turns[1::2] *= -1
    return turns


# Table 24 in transmission order, c0 first.
ZERO, SEVEN, TEN = map(_turns, (0xD9C3522E, 0x9C3522ED, 0x7B8C9607))


def _headers(iq: NDArray[np.complex64]) -> Iterator[int]:
    """Find every full synchronisation header, trying both sample phases."""
    for phase in range(2):
        x = iq[phase::2]
        if len(x) < HEADER // 2:
            continue
        turns = (x[1:] * x[:-1].conj()).imag
        # Normalise each symbol separately so a single spike cannot stand
        # in for a preamble. The energy bounds the sum of adjacent products.
        energy = np.correlate(abs(x) ** 2, np.ones(32, np.float32))
        score = np.correlate(turns, ZERO) / np.maximum(energy, 1e-25)
        # Eight successive near-matches. Do not depend on a burst edge.
        size = len(x) - HEADER // 2 + 1
        starts = np.flatnonzero(score[:size] > 0.45)
        for offset in range(32, 256, 32):
            starts = starts[score[starts + offset] > 0.45]
        if not starts.size:
            continue
        # Both distinct delimiter symbols must follow at exactly this clock.
        for offset, code in ((256, SEVEN), (288, TEN)):
            indices = starts + offset
            values = turns[indices[:, None] + np.arange(31)]
            starts = starts[(values @ code) > 0.55 * energy[indices]]
        yield from (phase + 2 * at for at in starts.tolist())


def _burst(iq: NDArray[np.complex64], at: int, noise: float) -> tuple[int, float]:
    """Follow energy from a proved header, stopping at quiet or the PHY length limit."""
    power = float(np.mean(abs(iq[at : at + HEADER]) ** 2))
    data = iq[at + HEADER : at + MAX_FRAME]
    blocks = data[: data.size // SYMBOL * SYMBOL].reshape(-1, SYMBOL)
    levels = np.mean(abs(blocks) ** 2, axis=1)
    quiet = np.flatnonzero(levels < max(2 * noise, power / 4))
    stop = at + HEADER + (int(quiet[0]) * SYMBOL if quiet.size else data.size)
    return stop, power


def _bounded(spans: list[Span]) -> tuple[Span, ...]:
    """Keep every distinct burst, merging the closest gaps only when the list is very long."""
    merged = merge_spans(spans, 0.0)
    if len(merged) <= MAX_SPANS:
        return tuple(merged)
    gaps = sorted(b.start - a.stop for a, b in itertools.pairwise(merged))
    cut = gaps[len(merged) - MAX_SPANS - 1]
    return tuple(merge_spans(merged, cut))


class _Scan:
    """One channel's bursts, fed from bounded windows of the tuned stream."""

    __slots__ = ("noise", "pending", "samples", "spans", "start", "strongest")

    def __init__(self, noise: float) -> None:
        self.noise = noise
        self.pending: list[NDArray[np.complex64]] = []
        self.samples = 0
        self.start: int | None = None
        self.spans: list[Span] = []
        self.strongest = 0.0

    def add(self, row: NDArray[np.complex64], first: int) -> None:
        if self.start is None:
            self.start = first
        self.pending.append(row.copy())
        self.samples += row.size

    def _run(self, part: NDArray[np.complex64], base: int, *, final: bool) -> None:
        for at in _headers(part):
            # Let the next overlapping window follow a burst near this window's end.
            if not final and at + MAX_FRAME > part.size:
                continue
            stop, power = _burst(part, at, self.noise)
            self.spans.append(Span((base + at) / RATE, (base + stop) / RATE))
            self.strongest = max(self.strongest, power)

    def _process(self, win: int, overlap: int) -> None:
        part = np.concatenate(self.pending)
        self._run(part[:win], self.start or 0, final=False)
        rest = part[win - overlap :].copy()
        self.pending = [rest] if rest.size else []
        self.samples = rest.size
        self.start = (self.start or 0) + win - overlap

    def drain(self, *, full: bool, win: int, overlap: int, minimum: int) -> None:
        while self.samples >= win:
            self._process(win, overlap)
        if full and self.samples >= minimum:
            self._run(np.concatenate(self.pending), self.start or 0, final=True)
            self.pending.clear()
            self.samples = 0
            self.start = None


def _chunks(subject: SliceSubject, seconds: float) -> Iterator[NDArray[np.complex64]]:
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
    subject: SliceSubject, channels: list[tuple[int, int]], seconds: float
) -> dict[int, _Scan]:
    survey = subject.survey
    cuts = [Cut(hz - survey.centre_hz, WIDTH, RATE) for _, hz in channels]
    bank = Bank(survey.rate_hz, cuts, budget=64 << 20)
    scans = [
        _Scan(survey.noise_density(hz - WIDTH // 2, hz + WIDTH // 2) * WIDTH) for _, hz in channels
    ]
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
    return {channel: scans[index] for index, (channel, _) in enumerate(channels)}


def _scan_tune(subject: SliceSubject, hz: int, seconds: float) -> _Scan:
    noise = subject.survey.noise_density(hz - WIDTH // 2, hz + WIDTH // 2) * WIDTH
    scan = _Scan(noise)
    at = 0.0
    while at < seconds:
        if not subject.checkpoint():
            break
        length = min(WINDOW_S, seconds - at)
        if length < MIN_S:
            break
        part = subject.tune(hz, WIDTH, at, length, RATE)
        final = at + WINDOW_S >= seconds
        scan._run(part, round(at * RATE), final=final)
        if final:
            break
        at += WINDOW_S - OVERLAP_S
    return scan


class IEEE802154:
    name = "ieee802154"
    version = 3
    scope: Literal["slice"] = "slice"
    types = ("ieee802154",)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {"channel": Fact(low=11, high=26)}

    def wants(self, candidate: Candidate) -> bool:
        return False  # a short burst need not have a search candidate

    def examine(self, subject: SliceSubject, context: Context) -> Iterator[Evidence]:
        survey = subject.survey
        channels: list[tuple[int, int]] = []
        if survey.usable_hz < WIDTH:
            # A capture barely wider than the channel has no flat band to hold it.
            reach = survey.rate_hz / 2 - WIDTH / 2
        else:
            # The skirts may reach past the usable band, never past the capture.
            reach = min(survey.usable_hz / 2 + 50_000, survey.rate_hz / 2) - WIDTH / 2
        for number in range(11, 27):
            hz = 2_405_000_000 + (number - 11) * 5_000_000
            if abs(hz - survey.centre_hz) > reach:
                continue
            channels.append((number, hz))
        if not channels:
            return
        rate = survey.rate_hz
        if 0 < rate <= 50_000_000 and rate % 1000 == 0:
            scans = _scan_bank(subject, channels, survey.seconds)
        else:
            scans = {}
            for number, hz in channels:
                if not subject.checkpoint():
                    break
                scans[number] = _scan_tune(subject, hz, survey.seconds)
        for number, hz in channels:
            scan = scans.get(number)
            if scan is None or not scan.spans:
                continue
            unique = merge_spans(scan.spans, 0.0)
            spans = _bounded(unique)
            half_capture = survey.rate_hz // 2
            low = max(hz - REACH, survey.centre_hz - half_capture)
            high = min(hz + REACH, survey.centre_hz + half_capture)
            candidate = Candidate(
                -1,
                low,
                high,
                hz,
                10 * float(np.log10(max(scan.strongest / max(scan.noise, 1e-25) - 1, 1e-3))),
                float(survey.max_db[survey.index(low) : survey.index(high) + 1].max()),
                sum(span.seconds for span in unique) / survey.seconds,
                spans,
                origin="detector",
            )
            yield Evidence(self.types[0], Certainty.MEASURED, 0.9, {"channel": number}, candidate)


DETECTORS = (IEEE802154(),)
