"""Calibration on invented scores, and the CI false-name gate on synthetic scenes."""

from __future__ import annotations

import numpy as np
import pytest

from airsweeper import bench
from airsweeper.model import Certainty, Evidence
from airsweeper.modulation_advisor import MarginCalibrator
from airsweeper.synth import interference
from airsweeper.synth.base import IQ, Generator, gfsk, random_bits
from airsweeper.synth.scene import Placement, mix


def _calibrator() -> MarginCalibrator:
    return MarginCalibrator(
        {
            "a": [{"a": 2.0, "b": 0.0}, {"a": 4.0, "b": 0.0}, {"a": 0.0, "b": 50.0}],
            "b": [{"a": 0.0, "b": 8.0}, {"a": 0.0, "b": 12.0}],
        },
        minimum_z=-1.0,
    )


def test_the_same_winning_margin_can_be_typical_for_one_class_only() -> None:
    advisor = _calibrator()
    assert advisor.advise({"a": 1.75, "b": 0.0}) == Evidence("a", Certainty.LIKELY)
    assert advisor.advise({"a": 0.0, "b": 1.75}) is None
    assert advisor.advise({"a": 0.0, "b": 7.5}) == Evidence("b", Certainty.LIKELY)
    assert advisor.advise({"a": 0.0, "b": 7.0}) is None


@pytest.mark.parametrize(
    "scores",
    [
        {"a": 10.0, "b": 10.0},
        {"a": 10.0},
        {"a": 10.0, "b": 0.0, "c": 0.0},
        {"a": 10.0, "b": float("nan")},
        {"a": float("inf"), "b": 0.0},
        {"a": 1.7e308, "b": -1.7e308},
    ],
)
def test_advisor_abstains_when_there_is_no_valid_unique_winner(scores: dict[str, float]) -> None:
    assert _calibrator().advise(scores) is None


def test_constant_margins_cannot_be_calibrated() -> None:
    with pytest.raises(ValueError, match="varied correct margins"):
        MarginCalibrator(
            {
                "a": [{"a": 5.0, "b": 2.0}, {"a": 3.0, "b": 0.0}],
                "b": [{"a": 0.0, "b": 1.0}, {"a": 0.0, "b": 2.0}],
            },
            minimum_z=-1.0,
        )


RATE, SPS, SECONDS = 16_000, 32, 0.128
CENTRE = 100_000_000
BINS = {"shape-a": 4, "shape-b": 8}


def _toy_shape(label: str, tone_bin: int) -> Generator:
    def make(rng: np.random.Generator, seconds: float) -> IQ:
        bits = random_bits(rng, round(seconds * RATE / SPS))
        return gfsk(bits, SPS, RATE, tone_bin * RATE / SPS, 0.0)

    return Generator(label, RATE, 10_000, (CENTRE, CENTRE), make)


def _toy_scores(placements: list[Placement], seed: int) -> dict[str, float]:
    # A fixed test-only score head. Each shape needs energy on both of its tones.
    iq = mix(placements, CENTRE, RATE, SECONDS, np.random.default_rng(seed))
    power = (np.abs(np.fft.fft(iq.reshape(-1, SPS), axis=1)) ** 2).sum(axis=0)
    return {label: float(min(power[k], power[-k]) / power.sum()) for label, k in BINS.items()}


def test_synthetic_advice_meets_negative_scene_gate() -> None:
    shapes = {label: _toy_shape(label, k) for label, k in BINS.items()}

    def scores_for(label: str, seed: int) -> dict[str, float]:
        return _toy_scores([Placement(shapes[label], CENTRE, 6 + seed % 13)], seed)

    advisor = MarginCalibrator(
        {label: [scores_for(label, seed) for seed in range(32)] for label in shapes},
        minimum_z=-3.0,
    )
    for label in shapes:
        advice = [advisor.advise(scores_for(label, seed)) for seed in range(100, 120)]
        accepted = [hint for hint in advice if hint is not None]
        assert len(accepted) >= 16, (label, advice)  # Rejecting everything is not useful.
        assert {(hint.type, hint.certainty) for hint in accepted} == {(label, Certainty.LIKELY)}

    carrier = Generator("carrier", 48_000, 1000, (CENTRE, CENTRE), interference.carrier)
    pulses = Generator("pulses", 2_000_000, 1_900_000, (CENTRE, CENTRE), interference.pulses)
    results = []
    for seed in range(200, 220):
        for kind, placements in (
            ("noise", []),
            ("carriers", [Placement(carrier, CENTRE + (seed - 210) * 500, 25.0)]),
            ("pulses", [Placement(pulses, CENTRE, 20.0)]),
        ):
            hint = advisor.advise(_toy_scores(placements, seed))
            others = () if hint is None else ((hint.type, int(hint.certainty)),)
            results.append(
                bench.Result(bench.Task("negative", kind, 0, seed), others=others, candidates=1)
            )
    problems = bench.judge(bench.summarise(results))
    assert not problems, problems
