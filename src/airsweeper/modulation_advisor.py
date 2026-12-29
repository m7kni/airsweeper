"""Open-set advice from class scores. No model is loaded and advice is never enabled by default."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from math import isfinite
from statistics import mean, stdev
from typing import Literal

import numpy as np
from numpy.typing import NDArray
from scipy import signal

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.model import Candidate, Certainty, Evidence, Fact

SAMPLE_RATE_HZ = 48_000
SAMPLES = 8192


def spectral_shape(iq: NDArray[np.complex64]) -> NDArray[np.float64]:
    """Compare distribution across neighbouring bands and changes in envelope."""
    if iq.shape != (SAMPLES,) or not np.iscomplexobj(iq) or not np.isfinite(iq).all():
        raise ValueError(f"expected {SAMPLES} finite complex samples")
    samples = iq.astype(np.complex128)
    peak = np.abs(samples).max()
    if not peak:
        raise ValueError("silent example")
    samples /= peak
    # Remove the mean phase step before comparing shapes at different tunings.
    lag = np.vdot(samples[:-1], samples[1:])
    samples *= np.exp(-1j * np.arange(SAMPLES) * np.angle(lag))
    frames = samples.reshape(64, 128) * np.hanning(130)[1:-1]
    power = np.abs(np.fft.fftshift(np.fft.fft(frames), axes=1)) ** 2
    bands = power.reshape(64, 32, 4).sum(axis=(0, 2))
    envelope = np.abs(samples).reshape(-1, 16).mean(axis=1)
    envelope /= envelope.mean()
    switching = np.sqrt(np.mean(np.diff(envelope) ** 2))
    return np.concatenate((np.sqrt(bands / bands.sum()), [envelope.std(), switching]))


def _valid_scores(scores: Mapping[str, float], classes: frozenset[str]) -> bool:
    return scores.keys() == classes and all(map(isfinite, scores.values()))


def _winner_margin(scores: Mapping[str, float]) -> tuple[str, float] | None:
    winner = max(scores, key=scores.__getitem__)
    margin = scores[winner] - max(value for label, value in scores.items() if label != winner)
    if margin <= 0 or not isfinite(margin):
        return None
    return winner, margin


class MarginCalibrator:
    """Standardise winning margins within each class before giving optional advice.

    Supply labelled score rows from a fixed head on examples held out from training,
    grouped by true class. Each row must score exactly those classes, higher is better.
    Only uniquely correct predictions estimate the typical winning margin and its sample
    standard deviation. Choose minimum_z against separate negative scenes and refit
    when the score source changes. A z-score is not a probability or a protocol check.
    """

    def __init__(
        self,
        labelled_scores: Mapping[str, Iterable[Mapping[str, float]]],
        *,
        minimum_z: float,
    ) -> None:
        self._classes = frozenset(labelled_scores)
        if len(self._classes) < 2 or "" in self._classes:
            raise ValueError("calibration needs at least two named classes")
        if not isfinite(minimum_z):
            raise ValueError("minimum z-score must be finite")
        self._minimum_z = minimum_z
        self._stats: dict[str, tuple[float, float]] = {}
        for label, rows in labelled_scores.items():
            margins = []
            for scores in rows:
                if not _valid_scores(scores, self._classes):
                    raise ValueError("calibration rows must score every class with finite values")
                result = _winner_margin(scores)
                if result is not None and result[0] == label:
                    margins.append(result[1])
            if len(margins) < 2 or not (spread := stdev(margins)) or not isfinite(spread):
                raise ValueError(f"class {label!r} needs varied correct margins for calibration")
            self._stats[label] = mean(margins), spread

    def advise(self, scores: Mapping[str, float]) -> Evidence | None:
        """Return a LIKELY hint or abstain on ambiguity, invalid scores or a low margin."""
        if not _valid_scores(scores, self._classes):
            return None
        result = _winner_margin(scores)
        if result is None:
            return None
        label, margin = result
        centre, spread = self._stats[label]
        z = (margin - centre) / spread
        if not isfinite(z) or z < self._minimum_z:
            return None
        # Leave Evidence.score at zero: a z-score is not comparable with other detectors.
        return Evidence(label, Certainty.LIKELY)


type Cuts = Mapping[str, Iterable[NDArray[np.complex64]]]


def _windows(channel: Channel, size: int) -> Iterable[NDArray[np.complex64]]:
    """Intersect the two ordered timelines. Never fill a window across a gap."""
    spans = iter(channel.candidate.spans)
    air = next(spans, None)
    for time, part in zip(channel.times, channel.pieces, strict=True):
        while air and air.start < time.stop:
            start = part.start + max(0, round((air.start - time.start) * channel.rate_hz))
            stop = min(part.stop, part.start + round((air.stop - time.start) * channel.rate_hz))
            if start + size <= stop:
                yield channel.iq[start : start + size]
            if air.stop > time.stop:
                break
            air = next(spans, None)


class ModulationAdvisor:
    """Explicitly constructed channel detector. No automatic registration or model loading.

    Give independent labelled reference and calibration cuts, each 8192 samples at 48 kS/s.
    Only broad modulation names are eligible. In addition to the standardised margin, require
    proximity to a reference: an unfamiliar signal can beat a still worse alternative.
    """

    name = "modulation-advisor"
    version = 1
    scope: Literal["channel"] = "channel"
    types: tuple[str, ...] = ("ook-device", "fsk-device")
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {}

    def __init__(self, references: Cuts, calibration: Cuts, *, minimum_z: float) -> None:
        if set(references) != set(self.types) or set(calibration) != set(self.types):
            raise ValueError("expected OOK and FSK device examples")
        self._centres = {}
        for label, examples in references.items():
            shapes = [spectral_shape(iq) for iq in examples]
            if not shapes:
                raise ValueError(f"no reference for {label}")
            self._centres[label] = np.mean(shapes, axis=0)
        scores = {
            label: [self._scores(iq) for iq in examples] for label, examples in calibration.items()
        }
        self._calibrator = MarginCalibrator(scores, minimum_z=minimum_z)
        self._floor = {
            label: min(row[label] for row in rows if row[label] == max(row.values()))
            for label, rows in scores.items()
        }

    def _scores(self, iq: NDArray[np.complex64]) -> dict[str, float]:
        shape = spectral_shape(iq)
        return {
            label: -float(np.linalg.norm(shape - centre)) for label, centre in self._centres.items()
        }

    def wants(self, candidate: Candidate) -> bool:
        return (
            0 < candidate.width_hz < SAMPLE_RATE_HZ
            and candidate.longest_s >= SAMPLES / SAMPLE_RATE_HZ
        )

    def examine(self, subject: Channel, context: Context) -> Iterable[Evidence]:
        """Inspect one continuous cut only. Never join separate bursts to fill a window."""
        if not self.wants(subject.candidate):
            return
        rate = subject.rate_hz
        size = (SAMPLES * rate + SAMPLE_RATE_HZ - 1) // SAMPLE_RATE_HZ
        for iq in _windows(subject, size):
            if rate != SAMPLE_RATE_HZ:
                iq = signal.resample(iq, SAMPLES)
            if not np.isfinite(iq).all() or not iq.any():
                return
            scores = self._scores(iq)
            advice = self._calibrator.advise(scores)
            if advice is not None and scores[advice.type] >= self._floor[advice.type]:
                yield advice
            return
