"""Local interference: combs of lines, pulses across the whole slice, and carriers with nothing on them.

Idle 100BASE-TX follows ANSI X3.263 and IEEE 802.3 clause 25. Video line totals follow CTA-861.
The other rules describe measured patterns without identifying their sources.
"""

from __future__ import annotations

from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass, replace
from fractions import Fraction
from functools import cache
from itertools import islice

import numpy as np
from numpy.typing import NDArray
from scipy import fft, stats

from airsweeper.candidates import band_power, merge_spans
from airsweeper.channel import Channel
from airsweeper.detectors.base import Context, SliceSubject
from airsweeper.model import (
    Candidate,
    Certainty,
    Evidence,
    Fact,
    Span,
    overlap_s,
    score_count,
    score_db,
)
from airsweeper.survey import UNDER, Survey

SPACING_HZ = (20_000, 320_000)
TEETH = 8
TOOTH_SLACK_HZ = 4000
RASTERS_HZ = (6250, 12_500, 25_000, 50_000, 100_000, 200_000)
RASTER_SLACK_HZ = 125
CLUSTER_HZ = 16_000  # local spurs lie this close to the strongest of them
# Up to this rate four one-second transforms of the whole slice are cheap. Above it
# the fine spectra cover only the tuned bands around candidate groups.
FULL_RATE_HZ = 2_500_000
WIDEST_RATE_HZ = 10_000_000
BAND_HZ = 100_000


def _comb(low: list[Candidate]) -> Candidate:
    centres = tuple(c.centre_hz for c in low)
    return Candidate(
        id=-1,
        low_hz=min(c.low_hz for c in low),
        high_hz=max(c.high_hz for c in low),
        centre_hz=(centres[0] + centres[-1]) // 2,
        snr_db=max(c.snr_db for c in low),
        peak_db=max(c.peak_db for c in low),
        duty=max(c.duty for c in low),
        spans=max(low, key=lambda c: c.duty).spans,
        origin="detector",
        teeth=centres,
    )


# ANSI X3.263 (TP-PMD), referenced by IEEE 802.3 clause 25. Idle is
# scrambled ones. The scrambler repeats after 2047 bits and MLT-3
# returns to its starting level after four such periods.
IDLE_HZ = 125_000_000 / (4 * 2047)


@cache
def _idle_power() -> NDArray[np.float64]:
    register = 0x7FF
    advances = []
    for _ in range(2047):
        bit = ((register >> 10) ^ (register >> 8)) & 1
        advances.append(1 - bit)
        register = (register << 1 | bit) & 0x7FF
    levels = np.array([0.0, 1.0, 0.0, -1.0])[np.cumsum(advances * 4) % 4]
    return np.abs(np.fft.fft(levels)[1::2]) ** 2


def _idle_match(subject: SliceSubject) -> tuple[float, float] | None:
    """Match the relative powers of both interleaved families of odd harmonics."""
    survey = subject.survey
    if survey.rate_hz < 4_000_000 or survey.seconds < 0.02:
        return None
    step = 2 * IDLE_HZ
    bins = survey.bin_hz
    count = int(survey.usable_hz / step) - 2
    if count < 90:
        return None
    grid = (np.arange(count) - count // 2) * step
    phases = np.arange(0, step, bins / 2)
    hz = grid[None, :] + phases[:, None]
    at = np.rint(hz / bins).astype(int) + survey.freqs.size // 2
    power = 10.0 ** ((survey.mean_db.astype(float) - survey.floor_db) / 10)
    lines = power[at - 1] + power[at] + power[at + 1] - 3
    lines[np.abs(hz) < 3 * bins] = 0
    # One strong station or the receiver's centre spike cannot set the alignment.
    scores = np.median(lines, axis=1)
    best = int(np.argmax(scores))
    middle = np.median(scores)
    if scores[best] < middle + max(0.2, 7 * np.median(np.abs(scores - middle))):
        return None
    values = lines[best]
    values = np.minimum(values, np.quantile(values, 0.98))
    values -= values.mean()
    # The receiver can be tuned anywhere. Compare every cyclic shift without
    # constructing a matrix of thousands of copies of the spectrum.
    pattern = _idle_power()
    full = np.resize(pattern, pattern.size + count - 1)
    total = np.concatenate(([0.0], np.cumsum(full)))
    squares = np.concatenate(([0.0], np.cumsum(full**2)))
    spread = squares[count:] - squares[:-count] - (total[count:] - total[:-count]) ** 2 / count
    norms = np.linalg.norm(values) * np.sqrt(np.maximum(spread, 0))
    corr = np.correlate(full, values, "valid") / np.maximum(norms, 1e-20)
    score = float(corr.max())
    if score < max(0.75, 4.6 / np.sqrt(count / 2)):
        return None
    return score, float(phases[best])


def _steady_teeth(teeth: list[Candidate], spacing: float) -> Iterator[Evidence]:
    facts = {"spacing": round(spacing, 1), "teeth": len(teeth)}
    score = score_count(len(teeth), TEETH)
    for target in (_comb(teeth), *teeth):
        yield Evidence("comb-steady", Certainty.MEASURED, score, facts, target)


def _cluster_anchors(lines: Collection[Candidate]) -> list[Candidate]:
    """The strongest line of each close group, strongest first. A lone carrier has no group."""
    anchors: list[Candidate] = []
    for c in sorted(lines, key=lambda c: -c.snr_db):
        if any(abs(c.centre_hz - a.centre_hz) <= CLUSTER_HZ for a in anchors):
            continue
        near = [d for d in lines if abs(c.centre_hz - d.centre_hz) <= CLUSTER_HZ]
        if len(near) >= 3 and sum(d.duty > 0.85 for d in near) >= 2:
            anchors.append(c)
    return anchors


def _line_spectra(subject: SliceSubject, centre: int | None = None) -> NDArray[np.float32]:
    """One Hz bins at four times. A faint continuous line can look intermittent in the survey.

    With a centre, only the BAND_HZ around it.
    """
    survey = subject.survey
    rate = survey.rate_hz if centre is None else BAND_HZ
    window = np.hanning(rate).astype(np.float32)
    spectra = []
    for t in np.linspace(0, survey.seconds - 1, 4):
        if centre is None:
            iq = subject.read(float(t), 1)
        else:
            # At this width tune does not filter twice: the change of rate does it.
            iq = subject.tune(centre, survey.rate_hz, float(t), 1, rate)
        spectra.append(fft.fftshift(np.abs(fft.fft(iq * window)) ** 2))
    return np.stack(spectra)


def _persistent_lines(
    power: NDArray[np.float32], candidates: list[Candidate], zero: int
) -> dict[Candidate, NDArray[np.int64]]:
    """Track the strongest narrow line in each patch, rejecting bursts and broad peaks."""
    tracks = {}
    for c in candidates:
        low, high = max(0, c.low_hz - zero), min(power.shape[1], c.high_hz - zero)
        if high - low < 100:
            continue
        band = power[:, low:high]
        # A survey patch can contain several lines. Follow the same one
        # when another briefly overtakes it.
        middle = int(band.mean(axis=0).argmax())
        start = max(0, middle - 100)
        peaks = start + band[:, start : middle + 101].argmax(axis=1)
        if np.ptp(peaks) > 100:
            continue
        floor = np.median(band, axis=1)
        if np.any(band[np.arange(4), peaks] < 15 * floor) or np.any(floor <= 0):
            continue
        tracks[c] = peaks + low
    return tracks


def _spurs(
    power: NDArray[np.float32],
    tracks: dict[Candidate, NDArray[np.int64]],
    zero: int,
    anchor: Candidate,
) -> Iterator[Evidence]:
    """Look for independently moving lines or hum, with quiet spectrum between them."""
    middle = anchor.centre_hz - zero
    low, high = (
        max(power.shape[1] // 10, middle - CLUSTER_HZ),
        min(9 * power.shape[1] // 10, middle + CLUSTER_HZ),
    )
    windows = power[:, low:high]
    band = windows.mean(axis=0)
    if band.size < 8000:
        return
    # Medians in small blocks see the noise under the lines. A raised section
    # of the floor may be a weaker modulated station beside a strong line.
    blocks = np.median(band[: band.size // 250 * 250].reshape(-1, 250), axis=1)
    floor = float(np.median(blocks))
    if floor <= 0 or np.percentile(blocks, 95) > 2 * np.percentile(blocks, 5):
        return
    hot = band > 10 * floor
    if hot.mean() > 0.025 or band[hot].sum() < 0.55 * band.sum():
        return
    energy = windows[:, hot].sum(axis=1)
    if energy.max() > 3 * energy.min():
        return
    lines = [c for c, p in tracks.items() if low + 150 <= p.min() and p.max() < high - 150]
    if anchor not in lines or len(lines) < 3 or sum(c.duty > 0.85 for c in lines) < 2:
        return
    ref = tracks[anchor]
    # A pilot can carry power-supply hum as well. Look for persistent
    # mirror lines stronger than one per cent of the carrier on each side.
    reach = min(3000, int(ref.min()), power.shape[1] - 1 - int(ref.max()))
    offsets = np.arange(6, reach + 1)
    rows = np.arange(power.shape[0])[:, None]
    mirrors = np.minimum(power[rows, ref[:, None] - offsets], power[rows, ref[:, None] + offsets])
    # A wandering peak has broad skirts. A tone stands above its neighbours.
    peaks = mirrors[:, 4:-4]
    isolated = peaks > 5 * np.maximum(mirrors[:, :-8], mirrors[:, 8:])
    if np.any(np.all(isolated & (peaks > 0.01 * power[rows, ref[:, None]]), axis=0)):
        return
    drift = max(int(np.ptp(tracks[c] - ref)) for c in lines)
    if drift < 8 and not any(_hum(power, tracks[c], floor) for c in lines):
        return
    facts = {"teeth": len(lines), "relative_drift": drift}
    for target in (_comb(lines), *lines):
        yield Evidence("local-spurs", Certainty.MEASURED, 0.9, facts, target)


def _hum(power: NDArray[np.float32], track: NDArray[np.int64], floor: float) -> bool:
    """Symmetric mains sidebands and their second harmonic must follow the line."""
    for hz in (50, 60):
        if all(
            np.all(
                power[np.arange(4)[:, None], track[:, None] + offset + np.arange(-2, 3)].max(axis=1)
                > 15 * floor
            )
            for offset in (-2 * hz, -hz, hz, 2 * hz)
        ):
            return True
    return False


class SteadyComb:
    name = "steady-comb"
    version = 7
    scope = "slice"
    types = ("comb-steady", "ethernet-100tx", "local-spurs")
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {
        "correlation": Fact("", 0, 1),
        "spacing": Fact("Hz", *SPACING_HZ),
        "teeth": Fact("", 3, 1000),
        "relative_drift": Fact("Hz", 0, 200),
    }

    def wants(self, candidate: Candidate) -> bool:
        return candidate.width_hz < 60_000

    def examine(self, subject: SliceSubject, context: Context) -> Iterator[Evidence]:
        everything = sorted(subject.candidates, key=lambda c: c.centre_hz)
        left = [c for c in everything if c.duty > 0.85]
        claimed: set[int] = set()
        if len(everything) >= TEETH and (idle := _idle_match(subject)):
            score, phase = idle
            step = 2 * IDLE_HZ
            # The spectrum covers the whole recording. A link need only
            # be steady while it is idle, which may be part of that time.
            lines = [
                c
                for c in everything
                if c.spans
                and abs((c.centre_hz - context.centre_hz - phase + step / 2) % step - step / 2)
                <= TOOTH_SLACK_HZ
            ]
            spans = [max(c.spans, key=lambda s: s.seconds) for c in lines if c.longest_s >= 0.2]
            teeth = [c for c in lines if c.duty > 0.85]
            if len(teeth) < TEETH and len(spans) >= TEETH:
                window = Span(
                    float(np.median([s.start for s in spans])),
                    float(np.median([s.stop for s in spans])),
                )
                lines = [c for c in lines if overlap_s(c.spans, [window]) > 0]
                teeth = [c for c in lines if overlap_s(c.spans, [window]) > 0.85 * window.seconds]
            if len(teeth) >= TEETH:
                teeth = self._weak_teeth(
                    lines, teeth, step, context.centre_hz + phase, TOOTH_SLACK_HZ
                )
                facts = {
                    "spacing": round(4 * IDLE_HZ, 1),
                    "teeth": len(teeth),
                    "correlation": round(score, 3),
                }
                for target in (_comb(teeth), *teeth):
                    yield Evidence("ethernet-100tx", Certainty.MEASURED, score, facts, target)
                taken = {c.id for c in teeth}
                claimed |= taken
                left = [c for c in left if c.id not in taken]
        width = subject.survey.usable_hz
        while len(left) >= TEETH:
            found = self._best(left, width)
            if not found:
                break
            teeth, spacing = found
            slack = min(TOOTH_SLACK_HZ, 0.04 * spacing)
            teeth = self._weak_teeth(everything, teeth, spacing, teeth[0].centre_hz, slack)
            yield from _steady_teeth(teeth, spacing)
            taken = {c.id for c in teeth}
            claimed |= taken
            left = [c for c in left if c.id not in taken]
        if context.seconds >= 4:
            yield from self._fine_lines(subject, [c for c in everything if c.id not in claimed])

    def _fine_lines(self, subject: SliceSubject, everything: list[Candidate]) -> Iterator[Evidence]:
        """Resolve weak teeth and irregular clusters among the lines that no coarse comb took."""
        survey = subject.survey
        wide = survey.rate_hz > FULL_RATE_HZ
        # A line covers a few survey bins, and those are wider at the higher rates.
        limit = 6000 if wide else 5000
        narrow = [c for c in everything if c.width_hz <= limit and not c.teeth]
        # Two steady lines are needed before paying for the fine spectra.
        if len(narrow) < 3 or sum(c.duty > 0.85 for c in narrow) < 2:
            return
        if wide:
            # Use a whole ratio to bound the filter. If the strongest group is not
            # interference, give the next group its own spectrum, but tune at most twice.
            if survey.rate_hz > WIDEST_RATE_HZ or survey.rate_hz % BAND_HZ:
                return
            for attempt, anchor in enumerate(_cluster_anchors(narrow)[:2]):
                # A keyed transmission can leave a fine peak in every one-second
                # window. Require a steady anchor before naming a fallback group.
                if attempt and anchor.duty <= 0.85:
                    break
                power = _line_spectra(subject, anchor.centre_hz)
                zero = anchor.centre_hz - BAND_HZ // 2
                tracks = _persistent_lines(power, narrow, zero)
                if anchor in tracks and (found := list(_spurs(power, tracks, zero, anchor))):
                    yield from found
                    break
            return
        power = _line_spectra(subject)
        zero = survey.centre_hz - survey.rate_hz // 2
        tracks = _persistent_lines(power, narrow, zero)
        # The survey bins are much wider than these lines. Use the same
        # tolerance for following the fine peaks and estimating chance hits.
        precise = [
            replace(c, centre_hz=zero + round(float(np.mean(p))))
            for c, p in tracks.items()
            if np.ptp(p) <= 20
        ]
        if len(precise) >= TEETH and (grid := self._best(precise, survey.usable_hz, slack=8)):
            matched, spacing = grid
            ids = {c.id for c in matched}
            teeth = [c for c in narrow if c.id in ids]
            yield from _steady_teeth(teeth, spacing)
        else:
            for anchor in _cluster_anchors(tracks):
                if anchor in tracks:
                    found = list(_spurs(power, tracks, zero, anchor))
                    yield from found
                    # Two groups can lie close together. Name each line once.
                    taken = {e.candidate for e in found}
                    tracks = {c: p for c, p in tracks.items() if c not in taken}

    def _weak_teeth(
        self,
        items: list[Candidate],
        teeth: list[Candidate],
        spacing: float,
        first: float,
        slack: float,
    ) -> list[Candidate]:
        """Add lines that sit on the comb but were too weak or broken to help find it."""
        limit = max(t.snr_db for t in teeth) + 3
        chosen = {c.id for c in teeth}
        for c in items:
            away = (c.centre_hz - first + spacing / 2) % spacing - spacing / 2
            if abs(away) <= slack and c.snr_db < limit:
                chosen.add(c.id)
        return [c for c in items if c.id in chosen]

    def _best(
        self, items: list[Candidate], width: float, slack: int = TOOTH_SLACK_HZ
    ) -> tuple[list[Candidate], float] | None:
        centres = np.array([c.centre_hz for c in items], float)
        # the chance that some line lies near any given place, if lines were scattered at random
        chance = 1 - np.exp(-centres.size / width * 2 * slack)
        best: tuple[int, list[int], float] | None = None
        trials = max(1, centres.size * 8)
        for i in range(centres.size):
            for j in range(i + 1, min(centres.size, i + 9)):
                spacing = centres[j] - centres[i]
                if not SPACING_HZ[0] <= spacing <= SPACING_HZ[1]:
                    continue
                hits, steps, exact = self._walk(centres, i, spacing, slack)
                if len(hits) < TEETH or (best and len(hits) <= best[0]):
                    continue
                if any(
                    abs(exact - r * round(exact / r)) < RASTER_SLACK_HZ and exact / r < 2.5
                    for r in RASTERS_HZ
                ):
                    continue
                if stats.binom.sf(len(hits) - 3, max(1, steps - 1), chance) * trials > 1e-3:
                    continue
                best = (len(hits), hits, exact)
        return ([items[k] for k in best[1]], best[2]) if best else None

    def _walk(
        self, centres: NDArray[np.float64], start: int, spacing: float, slack: float
    ) -> tuple[list[int], int, float]:
        """Follow a comb upwards from one line, correcting the spacing as teeth are found."""
        hits, numbers, step, missed = [start], [0], spacing, 0
        k = 0
        slack = min(slack, 0.1 * spacing)
        while missed < 2:
            k += 1
            expected = centres[start] + k * step
            if expected > centres[-1] + slack:
                break
            near = int(np.argmin(np.abs(centres - expected)))
            if abs(centres[near] - expected) <= slack and near != hits[-1]:
                hits.append(near)
                numbers.append(k)
                missed = 0
                step = (centres[near] - centres[start]) / k
            else:
                missed += 1
        return hits, numbers[-1] + 1, step


class PulsedComb:
    name = "pulsed-comb"
    version = 1
    scope = "slice"
    types = ("comb-pulsed",)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {
        "teeth": Fact("", TEETH, 10_000),
        "burst": Fact("s", 0, 100),
        "bursts": Fact("", 3, 1e6),
    }

    def wants(self, candidate: Candidate) -> bool:
        return candidate.width_hz < 500_000 and len(candidate.spans) >= 3 and candidate.duty < 0.8

    def examine(self, subject: SliceSubject, context: Context) -> Iterator[Evidence]:
        items = list(subject.candidates)
        if len(items) < TEETH:
            return
        step = 0.01
        cells = max(1, int(context.seconds / step) + 1)
        on = np.zeros((len(items), cells), np.float32)
        for row, c in enumerate(items):
            for span in c.spans:
                on[row, int(span.start / step) : int(span.stop / step) + 1] = 1
        centred = on - on.mean(axis=1, keepdims=True)
        length = np.linalg.norm(centred, axis=1, keepdims=True)
        centred /= np.maximum(length, 1e-6)
        alike = centred @ centred.T > 0.8
        left = set(range(len(items)))
        while left:
            seed = max(left, key=lambda i: sum(alike[i, j] for j in left))
            members = sorted((j for j in left if alike[seed, j]), key=lambda j: items[j].centre_hz)
            left -= set(members) | {seed}
            if len(members) < TEETH:
                return
            teeth = [items[j] for j in members]
            if teeth[-1].centre_hz - teeth[0].centre_hz < 1_000_000:
                continue
            spans = teeth[0].spans
            facts = {
                "teeth": len(teeth),
                "bursts": len(spans),
                "burst": round(float(np.median([s.seconds for s in spans])), 4),
            }
            score = score_count(len(teeth), TEETH)
            for target in (_comb(teeth), *teeth):
                yield Evidence("comb-pulsed", Certainty.MEASURED, score, facts, target)


def _fills_slice(survey: Survey, spans: tuple[Span, ...]) -> bool:
    """Check the spectral shape at burst peaks, not just the search width."""
    if survey.bursts is None:
        return False
    low, high = np.searchsorted(
        survey.burst_freqs,
        [survey.centre_hz - survey.usable_hz / 2, survey.centre_hz + survey.usable_hz / 2],
    )
    if high - low < 10:
        return False
    # A wide search patch can include quiet skirts. Take one vote per
    # burst, bounding the work on long trains. Map cells are in half dB
    # relative to the local floor, so receiver gain slope divides out.
    peaks = []
    for i in np.linspace(0, len(spans) - 1, min(len(spans), 64), dtype=int):
        span = spans[i]
        start = round(span.start / survey.burst_row_s)
        stop = round(span.stop / survey.burst_row_s)
        rows = survey.bursts[start:stop, low:high]
        if rows.size:
            peaks.append(rows[rows.mean(axis=1).argmax()])
    if len(peaks) < 3:
        return False
    # Narrow carriers must not stand in for broadband energy. Require
    # all tenths of the passband to rise, within 3 dB of one another.
    profile = np.median(peaks, axis=0)
    levels = [np.median(part) for part in np.array_split(profile, 10)]
    return bool(min(levels) > UNDER and np.ptp(levels) <= 6)


class Pulses:
    name = "pulses"
    version = 2
    scope = "slice"
    types = ("pulses",)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {"pulses": Fact("", 1, 1e6), "rate": Fact("/s", 0, 1000)}

    def wants(self, candidate: Candidate) -> bool:
        return (
            candidate.origin not in {"detector", "fold"}
            and candidate.longest_s < 0.012
            and candidate.width_hz > 500_000
        )

    def examine(self, subject: SliceSubject, context: Context) -> Iterator[Evidence]:
        for c in subject.candidates:
            share = c.width_hz / subject.survey.usable_hz
            if share < 0.6 or len(c.spans) < 3 or not _fills_slice(subject.survey, c.spans):
                continue
            facts = {"pulses": len(c.spans), "rate": round(len(c.spans) / context.seconds, 2)}
            yield Evidence("pulses", Certainty.MEASURED, score_count(len(c.spans), 3), facts, c)


VIDEO_LINES = (525, 625, 750, 1125, 2250)


def _periodic(subject: SliceSubject, c: Candidate) -> tuple[float, bool, Span] | None:
    """Look for a coherent envelope clock. Clip isolated strong transmissions."""
    survey = subject.survey
    step = survey.burst_row_s
    # Join gaps of a few cycles, keeping quiet time between pulses in
    # the spectrum. Centre the bounded FFT on the longest active train.
    trains = merge_spans(c.spans, 0.08)
    if not trains or step >= 1 / 130:
        return None
    train = max(trains, key=lambda s: s.seconds)
    middle = (train.start + train.stop) / 2
    window = Span(max(train.start, middle - 2), min(train.stop, middle + 2))
    power = band_power(survey, c.low_hz, c.high_hz)[
        round(window.start / step) : round(window.stop / step)
    ]
    if power.size * step < 0.30:
        return None
    limit = np.percentile(power, 94)
    level = np.minimum(power, limit)
    level -= level.mean()
    size = fft.next_fast_len(8 * level.size)
    spectrum = np.abs(fft.rfft(level, size))
    scale = 1 / (step * size)
    lo, hi = round(45 / scale), round(65 / scale)
    peak = lo + int(np.argmax(spectrum[lo:hi]))
    rate = peak * scale
    if min(abs(rate - hz) for hz in (50, 60)) > 0.6 or peak * 3 >= spectrum.size:
        return None
    # A single short burst raises a whole band of bins. Require the line
    # to explain a substantial share of the changes over the recording.
    top = spectrum[peak]
    if top < 0.29 * np.linalg.norm(level) * np.sqrt(level.size) or top <= 8 * np.median(spectrum):
        return None
    pulsed = (
        np.mean(level > 0.35 * level.max()) < 0.30
        and min(spectrum[2 * peak], spectrum[3 * peak]) > 0.38 * top
    )
    return rate, bool(pulsed), window


def _line_rate(subject: SliceSubject, centre: float, spacing: float, shared: Span) -> float | None:
    """Verify the high rate in the instantaneous power across the lines."""
    rate = 400_000
    if shared.seconds < 0.1:
        return None
    duration = min(0.2, shared.seconds)
    start = shared.start + (shared.seconds - duration) / 2
    iq = subject.tune(centre, 2.5 * spacing, start, duration, rate)
    if iq.size < rate // 10:
        return None
    power = np.abs(iq) ** 2
    # A 30 ms radio burst can occupy 15% of this short window.
    power = np.minimum(power, np.percentile(power, 75))
    power -= power.mean()
    spectrum = np.abs(fft.rfft(power))
    hz = rate / power.size
    low, high = round((spacing - 1800) / hz), round((spacing + 1800) / hz)
    top = low + int(np.argmax(spectrum[low:high]))
    if spectrum[top] <= 0.10 * np.linalg.norm(power) * np.sqrt(power.size):
        return None
    return top * hz


class EnvelopeTiming:
    """Pulse trains and video timing. Line totals follow CTA-861 video timings."""

    name = "envelope-timing"
    version = 3
    scope = "slice"
    types = ("display-timing", "mains-pulses")
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {
        "rate": Fact("Hz", 49, 61),
        "line_rate": Fact("Hz", 24_000, 145_000),
        "teeth": Fact("", 1, 1000),
    }

    def wants(self, candidate: Candidate) -> bool:
        return (
            not candidate.teeth
            and candidate.width_hz < 45_000
            and (candidate.longest_s >= 0.30 or len(candidate.spans) >= 12 or candidate.duty > 0.35)
        )

    def examine(self, subject: SliceSubject, context: Context) -> Iterator[Evidence]:
        if subject.survey.bursts is None or context.seconds < 0.30:
            return
        clocks = [
            (c, hit)
            for c in sorted(subject.candidates, key=lambda c: c.centre_hz)
            if (hit := _periodic(subject, c))
        ]
        used = set()
        for i, (first, (rate, _, a)) in enumerate(clocks):
            if first.id in used:
                continue
            for second, (other, _, b) in clocks[i + 1 :]:
                spacing = second.centre_hz - first.centre_hz
                # The envelope is real. Its line peak and search margin
                # must fit below Nyquist before resampling the slice.
                if spacing > 145_000 or spacing + 1800 >= context.rate_hz / 2:
                    break
                if spacing < 24_000 or abs(other - rate) > 0.25 or second.id in used:
                    continue
                if min(abs(spacing / rate - lines) for lines in VIDEO_LINES) > 20:
                    continue
                centre = (first.centre_hz + second.centre_hz) / 2
                if not overlap_s(first.spans, second.spans):
                    continue
                shared = Span(max(a.start, b.start), min(a.stop, b.stop))
                line = _line_rate(subject, centre, spacing, shared)
                if not line or min(abs(line / rate - lines) for lines in VIDEO_LINES) > 3:
                    continue
                teeth = [
                    c
                    for c, (r, _, window) in clocks
                    if c.id not in used
                    and overlap_s([window], [shared]) >= 0.1
                    and abs(r - rate) < 0.25
                    and abs((c.centre_hz - first.centre_hz + line / 2) % line - line / 2) < 1800
                ]
                if len(teeth) < 2:
                    continue
                facts = {"teeth": len(teeth), "rate": round(rate, 2), "line_rate": round(line, 1)}
                for target in (_comb(teeth), *teeth):
                    yield Evidence("display-timing", Certainty.MEASURED, 1.0, facts, target)
                used.update(c.id for c in teeth)
                break
        pulses: list[Candidate] = []
        for c, (rate, pulsed, _) in clocks:
            if (
                pulsed
                and (context.mains_hz is None or abs(rate - context.mains_hz) <= 0.6)
                and c.id not in used
                and not any(
                    c.low_hz <= p.centre_hz <= c.high_hz or p.low_hz <= c.centre_hz <= p.high_hz
                    for p in pulses
                )
            ):
                pulses.append(c)
                for target in (_comb([c]), c):
                    yield Evidence(
                        "mains-pulses",
                        Certainty.MEASURED,
                        1.0,
                        {"rate": round(rate, 2), "teeth": 1},
                        target,
                    )


@dataclass(frozen=True)
class _Sweep:
    candidate: Candidate
    time: float
    hz: float
    slope: float


def _sweep(subject: SliceSubject, c: Candidate, span: Span) -> _Sweep | None:
    """Fit seven adjacent half-millisecond spectra in a short burst."""
    start = max(0.0, span.start - 0.002)
    stop = min(subject.survey.seconds, span.stop + 0.002)
    if stop - start < 0.0035:
        return None
    rate, width, size = 96_000, 48, 384
    iq = subject.tune(c.centre_hz, 40_000, start, stop - start, rate)
    count = iq.size // width
    if count < 7:
        return None
    rows = iq[: count * width].reshape(-1, width) * np.hanning(width)
    power = np.abs(fft.fft(rows, size, axis=1)) ** 2
    peaks = power.argmax(axis=1)
    strength = power.max(axis=1)
    first = int(np.argmax(np.convolve(strength, np.ones(7), "valid")))
    take = slice(first, first + 7)
    if np.median(strength[take]) <= 32 * np.median(power[take]):
        return None
    # Interpolate the peaks so FFT bin rounding cannot turn an unrelated
    # sweep into a plausible high-order harmonic.
    bins = peaks[take]
    indices = np.arange(first, first + 7)
    left = power[indices, bins - 1]
    right = power[indices, (bins + 1) % size]
    shift = 0.5 * (right - left) / np.maximum(2 * strength[take] - left - right, 1e-30)
    hz = np.fft.fftfreq(size, 1 / rate)[bins] + shift * rate / size
    t = (np.arange(7) - 3) * width / rate
    slope = float(t @ hz / (t @ t))
    middle = float(hz.mean())
    if abs(slope) < 5e5 or np.std(hz - t * slope) > 450:
        return None
    return _Sweep(c, start + (first + 3.5) * width / rate, c.centre_hz + middle, slope)


def _common_clock(a: _Sweep, b: _Sweep, base: float | None = None) -> float | None:
    """Compare the frequencies at the same instant and the fractional slopes."""
    if abs(a.time - b.time) > 0.0008 or a.hz <= 0 or b.hz <= 0:
        return None
    if abs((b.slope / b.hz) / (a.slope / a.hz) - 1) > 0.12:
        return None
    other = b.hz + (a.time - b.time) * b.slope
    if base is not None:
        return base if abs(other - round(other / base) * base) <= 90 else None
    ratio = Fraction(other / a.hz).limit_denominator(256)
    if not 1 <= ratio.numerator - ratio.denominator <= 8:
        return None
    base = a.hz / ratio.denominator
    if not 100_000 <= base <= 20_000_000 or abs(other - base * ratio.numerator) > 90:
        return None
    return base


class DriftingHarmonics:
    name = "drifting-harmonics"
    version = 1
    scope = "slice"
    types = ("drifting-harmonics",)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {
        "fundamental": Fact("Hz", 100_000, 20_000_000),
        "slope": Fact("Hz/s", -1e8, 1e8),
        "teeth": Fact("", 2, 1000),
    }

    def wants(self, candidate: Candidate) -> bool:
        return (
            not candidate.teeth
            and 3000 <= candidate.width_hz <= 55_000
            and any(0.002 <= s.seconds <= 0.013 for s in candidate.spans)
        )

    def examine(self, subject: SliceSubject, context: Context) -> Iterator[Evidence]:
        if len(subject.candidates) < 2 or context.rate_hz < 100_000:
            return
        items = sorted(subject.candidates, key=lambda c: -c.snr_db)[:48]
        sweeps = []
        for c in items:
            spans = (s for s in c.spans if 0.002 <= s.seconds <= 0.013)
            for span in islice(spans, 3):
                if found := _sweep(subject, c, span):
                    sweeps.append(found)
        sweeps.sort(key=lambda s: s.hz)
        used = set()
        for i, first in enumerate(sweeps):
            if first.candidate.id in used:
                continue
            for other in sweeps[i + 1 :]:
                if other.candidate.id in used or first.candidate.id == other.candidate.id:
                    continue
                if base := _common_clock(first, other):
                    # Ratios from non-adjacent lines may reduce to a different
                    # denominator. Test further sweeps against this same clock.
                    members = {round(first.hz / base): first.candidate}
                    for sweep in sweeps[i + 1 :]:
                        key = round(sweep.hz / base)
                        if (
                            sweep.candidate.id not in used
                            and key not in members
                            and _common_clock(first, sweep, base)
                        ):
                            members[key] = sweep.candidate
                    teeth = sorted(members.values(), key=lambda c: c.centre_hz)
                    facts = {
                        "fundamental": round(base),
                        "slope": round(first.slope),
                        "teeth": len(teeth),
                    }
                    for target in (_comb(teeth), *teeth):
                        yield Evidence(
                            "drifting-harmonics", Certainty.MEASURED, 0.95, facts, target
                        )
                    used.update(c.id for c in teeth)
                    break


def _pulsed_bursts(power: NDArray[np.float64]) -> int:
    """Look for both sides of the split rhythm before testing the faster clock."""
    slow = power[: power.size // 10 * 10].reshape(-1, 10).mean(axis=1)
    spectrum = np.abs(fft.rfft((slow - slow.mean()) * np.hanning(slow.size), 1 << 17))
    bins = (1 << 17) / 2000
    floor = np.median(spectrum[int(45 * bins) + 1 : int(58 * bins) + 1])
    # A single 62.5 Hz line can spill into both windows. Require a local maximum
    # on each side and at least a 3 dB dip across the whole central band.
    middle = spectrum[int(62.47 * bins) + 1 : int(62.57 * bins) + 1].max()
    resolved = True
    for low, high in ((62.18, 62.44), (62.60, 62.86)):
        start = int(low * bins) + 1
        index = start + np.argmax(spectrum[start : int(high * bins) + 1])
        peak = spectrum[index]
        if peak <= 0 or peak < floor * 10 ** (18 / 20):
            return 0
        if peak < middle * 10 ** (3 / 20) or peak <= max(spectrum[index - 1], spectrum[index + 1]):
            resolved = False

    spectrum = np.abs(fft.rfft((power - power.mean()) * np.hanning(power.size), 1 << 19))
    bins = (1 << 19) / 20_000
    floor = np.median(spectrum[int(920 * bins) + 1 : int(980 * bins) + 1])
    clock = spectrum[int(999.7 * bins) + 1 : int(1000.3 * bins) + 1].max()
    if clock <= 0 or clock < floor * 10 ** (12 / 20):
        return 0
    return _pulse_train(power, resolved)


def _phase_step(starts: list[int], levels: list[float]) -> bool:
    """Compare adjacent groups of 16 bursts on the 16 ms clock."""
    # A weaker overlapping train can cancel the stronger one in the mean.
    # Follow bursts within about 1.5 dB of the upper quartile or stronger.
    times = np.asarray(starts)[np.asarray(levels) >= 0.7 * np.percentile(levels, 75)]
    if times.size < 32:
        return False
    # Circular means handle wraparound. A fixed pair of interleaved trains
    # has the same mean on both sides. At 50 ppm even two seconds of drift
    # moves the phase by only 0.1 ms, well below the required 3.5 ms step.
    phase = np.exp(2j * np.pi * (times % 320) / 320)
    means = np.convolve(phase, np.full(16, 1 / 16), mode="valid")
    left, right = means[:-16], means[16:]
    shift = np.abs(np.angle(right * left.conj()))
    return bool(
        np.any(
            (times[31:] - times[:-31] <= 40_000)
            & (np.abs(left) >= 0.7)
            & (np.abs(right) >= 0.7)
            & (shift >= 2 * np.pi * 3.5 / 16)
        )
    )


def _pulse_train(power: NDArray[np.float64], resolved: bool) -> int:
    """Count isolated bursts only if their median shape includes a gap and a trailer."""
    # At 20 kS/s each sample spans 50 microseconds. Merge gaps up to three samples.
    smooth = np.convolve(power, np.full(4, 0.25), mode="same")
    background, high = np.percentile(smooth, [20, 95])
    threshold = max(4 * background, background + 0.35 * (high - background))
    edges = np.flatnonzero(np.diff(smooth > threshold, prepend=False, append=False))
    starts, ends = edges[::2], edges[1::2]
    if not starts.size:
        return 0
    separate = starts[1:] - ends[:-1] > 3
    starts, ends = starts[np.r_[True, separate]], ends[np.r_[separate, True]]
    # Only neighbours at least 1.8 ms long count towards the 4.5 ms separation.
    long = ends - starts >= 36
    starts, ends = starts[long], ends[long]
    spacing = np.diff(starts, prepend=-300, append=power.size + 300)
    isolated = (spacing[:-1] >= 90) & (spacing[1:] >= 90)

    onsets: list[int] = []
    levels: list[float] = []
    widths, kurtoses, before, after = [], [], [], []
    for start, end in zip(starts[isolated], ends[isolated], strict=True):
        if not 48 <= end - start <= 68 or not 300 <= start <= power.size - 300:
            continue
        level = power[start + 4 : end - 4].mean()
        if level <= 4 * background:
            continue
        # Refine both edges relative to this burst, excluding ramps from the flatness test.
        above = np.flatnonzero(power[start - 3 : end + 3] > 0.35 * level)
        if above.size < 40:
            continue
        left, right = start - 3 + above[0], start - 2 + above[-1]
        inside = power[left + 4 : right - 4]
        onsets.append(int(left))
        levels.append(float(level))
        widths.append(right - left)
        kurtoses.append(np.mean(inside**2) / inside.mean() ** 2)
        before.append(power[left - 26 : left - 6] / level)
        after.append(power[right : right + 25] / level)

    if len(widths) < max(25, int(4.5 * power.size / 20_000)):
        return 0
    # Median duration 2.65 to 3.25 ms, with nearly constant interior power.
    if not 53 <= np.median(widths) <= 65 or np.median(kurtoses) > 1.35:
        return 0
    # Align on the falling edge. Look for quiet at 0.15 to 0.55 ms and
    # a 100 to 450 microsecond trailer in the next overlapping window.
    profile = np.median(after, axis=0)
    trailer = profile[9:25]
    if np.median(before, axis=0).max() > 0.15 or profile[3:11].min() > 0.15:
        return 0
    if trailer.max() < 0.35 or not 2 <= np.count_nonzero(trailer > 0.25) <= 9:
        return 0
    return len(widths) if resolved or _phase_step(onsets, levels) else 0


class PulsedCarrier:
    name = "pulsed-carrier"
    version = 3
    scope = "channel"
    types = ("pulsed-carrier",)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {"bursts": Fact("", 25, 5000)}

    def wants(self, candidate: Candidate) -> bool:
        return candidate.width_hz <= 20_000

    def examine(self, subject: Channel, context: Context) -> Iterator[Evidence]:
        if subject.rate_hz < 25_000 or subject.seconds < 6 or len(subject.pieces) != 1:
            return
        power = np.abs(subject.resampled(20_000)).astype(float) ** 2
        if count := _pulsed_bursts(power):
            yield Evidence(
                "pulsed-carrier", Certainty.MEASURED, score_count(count, 25), {"bursts": count}
            )


class Carrier:
    """A line with no modulation for at least a second. Any measured signal type beats it; see naming.py."""

    name = "carrier"
    version = 2
    scope = "channel"
    types = ("carrier",)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {"steadiness": Fact("Hz", 0, 1e4)}

    def wants(self, candidate: Candidate) -> bool:
        return candidate.longest_s >= 1.2 and candidate.width_hz < 12_000

    def examine(self, subject: Channel, context: Context) -> Iterator[Evidence]:
        rate = subject.rate_hz
        size = rate  # one second
        whole = subject.iq if subject.candidate.duty > 0.85 else self._longest(subject)
        if whole.size < size:
            return
        starts = np.linspace(0, whole.size - size, min(4, whole.size // size)).astype(int)
        noise = subject.noise_power
        extra, tones, lines, snrs = [], [], [], []
        for start in starts:
            iq = whole[start : start + size]
            spectrum = fft.fftshift(np.abs(fft.fft(iq * np.hanning(size))) ** 2)
            spectrum *= 1.0 / (np.sum(np.hanning(size) ** 2) * size)  # sums to the mean power
            top = int(np.argmax(spectrum))
            line = float(spectrum[max(0, top - 10) : top + 11].sum())
            rest = float(spectrum.sum()) - line
            extra.append((rest - noise) / line)  # power beside the line that noise does not explain
            snrs.append(line / noise)
            lines.append(top - size // 2)
            # a tone or data on the carrier shows as a line in the envelope
            envelope = np.abs(iq)
            wobble = np.abs(fft.rfft((envelope / envelope.mean() - 1) * np.hanning(size)))
            offset = 8 + int(np.argmax(wobble[8:]))
            # A neighbouring line beats against the carrier. Ignore only its
            # narrow beat, and only if the mirror sideband is absent.
            if 30 <= offset < min(top, size - top) - 5:
                sides = [spectrum[k - 4 : k + 5].sum() for k in (top - offset, top + offset)]
                if (
                    max(sides) > 5 * min(sides)
                    and min(sides) < max(0.0002 * line, 20 * subject.noise_density)
                    and max(sides) < 0.02 * line
                ):
                    wobble[offset - 4 : offset + 5] = 0
            tones.append(20 * np.log10(wobble[8:].max() / (size / 4) + 1e-12))
        snr_db = 10 * float(np.log10(min(snrs)))
        doubt = 0.12 / min(snrs)  # the noise level is only known to about 12%
        if snr_db < -7 or max(extra) > 0.02 + 1.5 * doubt:
            return
        noise_tone = -snr_db - 10 * np.log10(size) + 21  # about the strongest line that noise makes
        if max(tones) > max(-30.0, noise_tone):
            return
        sure = max(extra) + doubt < 0.05 and noise_tone < -20
        yield Evidence(
            "carrier",
            Certainty.MEASURED if sure else Certainty.LIKELY,
            score_db(snr_db - 4),
            {"steadiness": float(np.ptp(lines))},
        )

    def _longest(self, subject: Channel) -> NDArray[np.complex64]:
        """The longest time on air without a break, less a little at each end."""
        edges = np.flatnonzero(np.diff(np.concatenate([[0], subject.active.astype(np.int8), [0]])))
        start, stop = max(edges.reshape(-1, 2).tolist(), key=lambda e: e[1] - e[0], default=(0, 0))
        trim = subject.rate_hz // 50
        return subject.iq[start + trim : max(start + trim, stop - trim)]


DETECTORS = (
    SteadyComb(),
    PulsedComb(),
    Pulses(),
    Carrier(),
    PulsedCarrier(),
    EnvelopeTiming(),
    DriftingHarmonics(),
)
