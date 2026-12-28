"""Slice tuning must keep relative phase and the passband without full-span phase arrays."""

from __future__ import annotations

import tracemalloc
from pathlib import Path

import numpy as np
from scipy import signal

from airsweeper.detectors.base import SliceSubject
from airsweeper.survey import make_survey
from airsweeper.synth.scene import Placement
from tests.helpers import CENTRE, record, tone

RATE = 600_000


def test_tune_bounds_mixer_space(tmp_path: Path) -> None:
    _, reader = record(tmp_path, [], 1, rate_hz=RATE)
    with reader:
        subject = SliceSubject(make_survey(reader), (), reader)
        offset = -231_123.125
        tracemalloc.start()
        try:
            actual = subject.tune(CENTRE + offset, RATE, 0.125, 0.5, RATE)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        # Allow the input, output and another span for scratch, not a full double complex ramp.
        assert peak < 3 * actual.nbytes
        iq = subject.read(0.125, 0.5)
        turns = offset / RATE * np.arange(iq.size)
        expected = iq * np.exp(-2j * np.pi * (turns % 1)).astype(np.complex64)
        np.testing.assert_array_equal(actual, expected)


def test_tune_preserves_band_edges_and_resampling_phase(tmp_path: Path) -> None:
    centre = CENTRE + 123_456
    placed = [Placement(tone(), centre + hz, 35) for hz in (-30_000, 5_000, 30_000)]
    _, reader = record(tmp_path, placed, 1, rate_hz=RATE)
    with reader:
        subject = SliceSubject(make_survey(reader), (), reader)
        iq = subject.read(0.03, 0.25001)
        turns = (centre - CENTRE) / RATE * np.arange(iq.size)
        mixed = iq * np.exp(-2j * np.pi * (turns % 1)).astype(np.complex64)
        for width in (60_000, 20_000, 60_000):
            # The two original zero-padded stages include the start and end transients.
            taps = signal.firwin(255, width / 2, fs=RATE).astype(np.float32)
            filtered = signal.oaconvolve(mixed, taps, mode="same")
            expected = signal.resample_poly(filtered, 5, 24)
            actual = subject.tune(centre, width, 0.03, 0.25001, 125_000)
            np.testing.assert_array_equal(actual, expected)
