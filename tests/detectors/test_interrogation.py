"""Invented tuned IQ through the 1030 MHz sweep detector."""

from __future__ import annotations

from dataclasses import replace
from functools import partial

import pytest

from airsweeper.model import Certainty
from airsweeper.synth import generators
from airsweeper.synth.interrogation import triplets
from airsweeper.synth.scene import Placement
from tests.harness import analyse, evidence

CENTRE = 1_030_000_000
TYPE = "legacy-interrogation"


def _sweep(make=triplets, *, hz=CENTRE, rate=6_000_000, signal_s=None):
    invented = replace(generators()[TYPE], make=make)
    return analyse(
        [Placement(invented, hz, 21, seconds=signal_s)],
        hz,
        0.36,
        rate_hz=rate,
        seed=10,
        detectors=[TYPE],
    )


def test_legacy_a_and_c_timing_through_the_sweep():
    findings = [hit for row in _sweep() if (hit := evidence(row, TYPE)) is not None]
    assert len(findings) == 1
    hit = findings[0]
    assert hit.certainty == Certainty.MEASURED
    assert hit.facts == {"mode_a_triplets": 6, "mode_c_triplets": 6}
    assert not hit.content
    assert hit.candidate is not None
    assert [span.start for span in hit.candidate.spans] == pytest.approx(
        [0.008 + i * 0.01 for i in range(12)], abs=0.5e-6
    )


@pytest.mark.parametrize(
    "make",
    [
        partial(triplets, p2_us=None),
        partial(triplets, p2_us=2.6),
        partial(triplets, fourth=True),
        partial(triplets, width_us=1.6),
    ],
    ids=["missing-p2", "mistimed-p2", "extra-pulse", "long-pulses"],
)
def test_near_misses_and_damage_are_not_interrogations(make):
    assert not any(evidence(row, TYPE) for row in _sweep(make))


def test_too_few_triplets_of_each_spacing_are_not_combined():
    # Four real-looking triplets, but only two of each mode.
    assert not any(evidence(row, TYPE) for row in _sweep(signal_s=0.04))


def test_passband_and_sample_rate_must_cover_the_pulses():
    assert not any(evidence(row, TYPE) for row in _sweep(hz=1_021_000_000))
    assert not any(evidence(row, TYPE) for row in _sweep(rate=4_900_000))


def test_dme_is_unchanged_in_the_same_slice():
    placed = [Placement(generators()["dme"], CENTRE, 25)]
    without = analyse(placed, CENTRE, 0.36, rate_hz=6_000_000, detectors=["dme"])
    with_interrogation = analyse(placed, CENTRE, 0.36, rate_hz=6_000_000, detectors=["dme", TYPE])
    assert any(evidence(row, "dme") for row in without)
    assert with_interrogation == without


def test_noise_does_not_get_a_timing_name():
    for seed in range(6):
        rows = analyse([], CENTRE, 0.36, seed=seed, rate_hz=6_000_000, detectors=[TYPE])
        assert not any(evidence(row, TYPE) for row in rows)
