"""Measure brief FM pulses with a sustained 32 kHz alternating lead.

The templates are empirical. No standard, sync word or payload check is known.
At 64 kbaud the measured opening is four high tones, 13 low/high pairs
and two low tones. Symbol 32 is high only for an extension. Do not read
the following field. Without sustained alternation, leave generic burst
timing to the channel measurements.

For one centred, continuous cut at 250 ksample/s use measure_pulse(iq). The
channel reader also requires the original edge timing and coherent lead on
unfiltered IQ for the first two distinct pulses in time order. Their start
spacing is not a repetition period. A template alone can match a shifted
window over an interrupted lead or a gap part way through a longer pulse.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import replace
from typing import Literal, NamedTuple

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view
from numpy.typing import NDArray
from scipy.signal import firwin

from airsweeper.channel import Channel, _to_rate
from airsweeper.detectors.base import Context, SliceSubject
from airsweeper.model import Candidate, Certainty, Evidence, Fact, FactValue, Span

_RATE = 250000
_FILTER = firwin(31, 0.48)
_SYMBOL = _RATE / 64000
_LEAD = round(32 * _SYMBOL)
_SHORT = round(33 * _SYMBOL)
_REFERENCE = np.exp(-2j * np.pi * 0.128 * np.arange(94))
_EXPECTED = np.array([1] * 4 + [-1, 1] * 13 + [-1, -1])
_CENTRES = np.rint((np.arange(33) + 0.5) * _SYMBOL - 0.5).astype(int)
# Compare phase steps wholly inside the known opening, never the indicator.
_INNER = np.arange(8, _LEAD - 8)
_STEPS = _EXPECTED[((_INNER + 0.5) / _SYMBOL).astype(int)]


class _Match(NamedTuple):
    start: int
    length: int
    score: float


def _matches(y: NDArray) -> Iterator[_Match]:
    """Score filtered IQ in bounded batches of overlapping lead windows."""
    power = abs(y) ** 2
    hz = np.angle(y[1:] * y[:-1].conj()) * _RATE / (2 * np.pi)
    margins = sliding_window_view(power, 64)
    leads = sliding_window_view(power, 114)
    intervals = sliding_window_view(hz, _REFERENCE.size)
    for offset in range(80, y.size - 211, 4096):
        stop = min(offset + 4096, y.size - 211)
        before = margins[offset - 74 : stop - 74 : 2].mean(axis=1)
        lead = leads[offset + 8 : stop + 8 : 2].mean(axis=1)
        keep = (lead > 0) & (lead >= 3 * before)
        if not keep.any():
            continue
        starts = np.arange(offset, stop, 2)[keep]
        before = before[keep]
        # Only symbols 4 to 29 alternate. Keep the line test inside them.
        interval = intervals[starts + 18]
        projection = interval * _REFERENCE
        tone = projection.mean(axis=1)
        line = abs(tone)
        deviation = interval.std(axis=1)
        valid = (
            (abs(interval.mean(axis=1)) <= 10000)
            & (line >= 10000)
            & (line <= 30000)
            & (line >= 0.4 * deviation)
        )
        for block in np.array_split(projection, 3, axis=1):
            valid &= (block.mean(axis=1) * tone.conjugate()).real >= 0.5 * line**2
        for i in np.flatnonzero(valid):
            start = int(starts[i])
            for length in (130, 270):
                if start + length + 74 > y.size:
                    continue
                after = margins[start + length + 10].mean()
                floor = (before[i] + after) / 2
                body = power[start + 8 : start + length - 8]
                average = body.mean()
                if average < 3 * floor or average < 2 * after:
                    continue
                if min(b.mean() for b in np.array_split(body, length // 32)) < floor + 0.24 * (
                    average - floor
                ):
                    continue
                score = line[i] / deviation[i] * (1 - floor / average)
                if score > 0:
                    yield _Match(start, length, float(score))


def measure_pulse(iq: NDArray) -> int | None:
    """Best nominal template (130 or 270 samples), not an edge duration.

    Supply one continuous vector of centred complex IQ at 250 ksample/s.
    Return None when no complete pulse qualifies.
    """
    best = max(_timed(iq), key=lambda pulse: pulse[3], default=None)
    if best is None:
        return None
    return 130 if best[1] <= 0.00059 else 270


def _distinct(iq: NDArray) -> Iterator[_Match]:
    """Keep the best alignment of each pulse for the spacing measurement."""
    best = None
    for match in _matches(iq):
        if best and match.start >= best.start + best.length:
            yield best
            best = None
        if best is None or match.score > best.score:
            best = match
    if best:
        yield best


def _rise(iq: NDArray, start: int) -> int | None:
    # Fit one amplitude step instead of taking the first noise peak. The
    # cumulative minimum minimises the squared error on the two sides.
    body = abs(iq[start + 8 : start + 122]).mean()
    floor = abs(iq[start - 74 : start - 10]).mean()
    step = abs(iq[start - 32 : start + 32]) - (body + floor) / 2
    edge = int(np.argmin(np.r_[0, np.cumsum(step)]))
    return start - 32 + edge if 0 < edge < 64 else None


def _clock(iq: NDArray, edge: int) -> int:
    # Choose a clock once, before checking any bits. Correlate the signed
    # phase increments with the known tones, allowing two samples of jitter.
    # Include the preceding sample to form the first phase increment.
    x = iq[edge + _INNER[0] - 1 - 2 : edge + _INNER[-1] + 1 + 2]
    steps = (x[1:] * x[:-1].conj()).imag
    scores = np.correlate(steps, _STEPS)
    return edge - 2 + int(np.argmax(scores))


def _duration(iq: NDArray, start: int, length: int) -> float | None:
    # Allow a sample of rounding at the end. Require the last symbol to be
    # present, followed by a drop that lasts beyond the next symbol. Later
    # isolated noise peaks cannot lengthen the pulse.
    half = (abs(iq[start + 8 : start + 122]) ** 2).mean() / 2
    for samples in (length, length - 1, length + 1):
        end = start + samples
        power = abs(iq[end - 4 : end + 12]) ** 2
        if (
            np.median(power[:4]) >= half
            and np.median(power[4:8]) < half
            and np.median(power[4:]) < half
        ):
            return samples / _RATE
    return None


def _opening(iq: NDArray, start: int) -> tuple[int, bool] | None:
    # Centre the symbol clock on this edge, independently for each pulse.
    # Track local drift with the median residual from the known tones. Seven
    # neighbours leave a majority even with two errors. Do not fit the flag.
    at = start + _CENTRES
    levels = np.angle(iq[at + 1] * iq[at - 1].conj()) * (_RATE / (4 * np.pi))
    residual = levels[:32] - 24000 * _EXPECTED
    local = np.median(sliding_window_view(residual, 7), axis=1)
    threshold = np.pad(local, 3, mode="edge")
    if np.count_nonzero((levels[:32] - threshold) * _EXPECTED <= 0) > 2:
        return None
    indicator = levels[32] - threshold[-1]
    if abs(indicator) < 10000:
        return None

    # Keep the independent 12-cycle line measurement on unfiltered IQ.
    x = iq[start + 18 : start + 19 + _REFERENCE.size]
    hz = np.angle(x[1:] * x[:-1].conj()) * (_RATE / (2 * np.pi))
    projection = hz * _REFERENCE
    tone = projection.mean()
    line = float(abs(tone))
    if abs(hz.mean()) > 10000 or not 10000 <= line <= 30000 or line < 0.4 * hz.std():
        return None
    if any(
        (block.mean() * tone.conjugate()).real < 0.5 * line**2
        for block in np.array_split(projection, 3)
    ):
        return None
    return round(line), bool(indicator > 0)


def _joined(iq: NDArray, filtered: NDArray, start: int) -> tuple[float, int, float, int] | None:
    # Look for the dip at the end of the first 33 symbols, not an arbitrary
    # fade in an extension. Both sides must have a complete opening.
    power = abs(iq[start : start + _SHORT + 32]) ** 2
    low = power < power[:_LEAD].mean() / 2
    dips = np.flatnonzero(low[_LEAD : _SHORT + 5])
    if not dips.size:
        return None
    stop = _LEAD + int(dips[0])
    if abs(stop - _SHORT) > 2:
        return None
    rise = np.flatnonzero(~low[stop:])
    if not rise.size:
        return None
    second = _clock(iq, start + stop + int(rise[0]))
    opening = _opening(iq, second)
    if not opening or opening[1]:
        return None
    duration = _duration(filtered, second, _SHORT)
    return (stop / _RATE, second, duration, opening[0]) if duration else None


def _timed(iq: NDArray) -> Iterator[tuple[int, float, int, float]]:
    if iq.size < 292:
        return
    filtered = np.convolve(iq, _FILTER, "same")
    for match in _distinct(filtered):
        edge = _rise(filtered, match.start)
        if edge is None:
            continue
        start = _clock(iq, edge)
        opening = _opening(iq, start)
        if not opening:
            continue
        line, extended = opening
        if not extended and match.length == 270:
            if joined := _joined(iq, filtered, start):
                first_duration, second, duration, following = joined
                yield start, first_duration, line, match.score
                yield second, duration, following, match.score
            continue
        if extended != (match.length == 270):
            continue
        expected = round(69 * _SYMBOL) if extended else _SHORT
        if duration := _duration(filtered, start, expected):
            yield start, duration, line, match.score


class Alternation:
    name = "alternation"
    version = 4
    scope: Literal["channel"] = "channel"
    types = ("alternating-pulse",)
    needs = ()
    facts: Mapping[str, Fact] = {
        "duration": Fact("s", 0.00045, 0.00118),
        "form": Fact(words=frozenset({"short", "extended"})),
        "spacing": Fact("s", 0.00045),
        "next_duration": Fact("s", 0.00045, 0.00118),
        "alternation": Fact("Hz", 32000, 32000),
        "line": Fact("Hz", 10000, 30000),
    }

    def wants(self, candidate: Candidate) -> bool:
        return 45000 <= candidate.width_hz <= 200000

    def examine(self, subject: Channel, context: Context) -> Iterator[Evidence]:
        if subject.rate_hz < 200000:
            return
        for piece in subject.pieces:
            if not subject.iq[piece].size:
                continue
            iq = _to_rate(subject.iq[piece], subject.rate_hz, _RATE)
            matches = _timed(iq)
            first = next(matches, None)
            if not first:
                continue
            start, duration, line, _ = first
            facts: dict[str, FactValue] = {
                "form": "short" if duration <= 0.00059 else "extended",
                "duration": duration,
                "alternation": 32000,
                "line": line,
            }
            if following := next(matches, None):
                facts["spacing"] = (following[0] - start) / _RATE
                facts["next_duration"] = following[1]
            yield Evidence("alternating-pulse", Certainty.MEASURED, 0.8, facts)
            return


class NarrowAlternation:
    """A short pulse may leave only its strongest line in the burst map."""

    name = "alternation-narrow"
    version = 1
    scope: Literal["slice"] = "slice"
    types = Alternation.types
    needs: tuple[str, ...] = ()
    facts = Alternation.facts

    def wants(self, candidate: Candidate) -> bool:
        return (
            candidate.origin == "burst"
            and 4000 <= candidate.width_hz < 45000
            and candidate.duty < 0.05
            and sum(s.seconds <= 0.0045 for s in candidate.spans) >= 2
        )

    def examine(self, subject: SliceSubject, context: Context) -> Iterator[Evidence]:
        if context.rate_hz < _RATE:
            return
        seen: list[int] = []
        for c in sorted(subject.candidates, key=lambda c: -c.snr_db)[:12]:
            if any(abs(hz - c.centre_hz) < 45000 for hz in seen):
                continue
            for span in sorted(c.spans, key=lambda s: s.seconds)[:12]:
                if span.seconds > 0.0045:
                    break
                start = max(0.0, span.start - 0.001)
                iq = subject.tune(c.centre_hz, 200000, start, span.seconds + 0.002, _RATE)
                channel = Channel(c, _RATE, iq, (Span(start, start + len(iq) / _RATE),), 0.0)
                if hit := next(Alternation().examine(channel, context), None):
                    yield replace(hit, candidate=c)
                    seen.append(c.centre_hz)
                    break


DETECTORS = (Alternation(), NarrowAlternation())
