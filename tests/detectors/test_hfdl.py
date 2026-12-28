"""Synthetic timing only, never recorded HFDL or valid messages."""

import numpy as np
import pytest

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.detectors.hfdl import Hfdl
from airsweeper.model import Candidate, Certainty, Evidence, Span
from airsweeper.synth.base import IQ
from airsweeper.synth.hfdl import RATE, bursts
from tests.harness import assert_named, evidence


def test_sweep() -> None:
    observed = assert_named("hfdl", Certainty.MEASURED, detectors=["hfdl"], rate_hz=192_000)
    hit = evidence(observed, "hfdl")
    assert hit and hit.certainty == Certainty.MEASURED
    assert hit.facts == {"slot_ms": pytest.approx(2462, abs=10)}
    assert not hit.content


def measure(x: IQ, *times: Span) -> list[Evidence]:
    spans = times or (Span(0, x.size / RATE),)
    candidate = Candidate(0, -1500, 1500, 0, 20, -30, 0.1, spans)
    channel = Channel(candidate, RATE, x, spans, 0.001)
    return list(Hfdl().examine(channel, Context(0, RATE, spans[-1].stop)))


def test_recording_time_not_concatenated_time() -> None:
    x = bursts(np.random.default_rng(4), 4.6)
    joined = np.concatenate((x[: round(2.1 * RATE)], x[round(2.4 * RATE) :]))
    assert measure(joined, Span(0, 2.1), Span(2.4, 4.6))
    assert not measure(joined)
    assert not measure(x, Span(0, 2.2), Span(3.2, 5.6))


@pytest.mark.parametrize("change", [{"period": 2.5}, {"baud": 2400}, {"common": False}])
def test_other_bursts(change: dict) -> None:
    assert not measure(bursts(np.random.default_rng(3), 4.6, **change))


def test_controls() -> None:
    rng = np.random.default_rng(2)
    x = bursts(rng, 4.6)
    assert measure(x)
    assert not measure(x[: 2 * RATE])
    assert not measure(np.zeros_like(x))
    assert not measure(rng.permutation(x))
    assert not measure((rng.normal(size=x.size) + 1j * rng.normal(size=x.size)).astype("c8"))
