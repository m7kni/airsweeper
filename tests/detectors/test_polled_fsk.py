"""Every call and answer is generated. No checksum has been found in the calls."""

from __future__ import annotations

import numpy as np
import pytest
from scipy import signal

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.detectors.polled_fsk import FIELD, PolledFsk, calls
from airsweeper.model import Candidate, Certainty, Span
from airsweeper.synth.base import IQ
from airsweeper.synth.polled_fsk import RATE, polls
from tests.harness import assert_named, evidence


@pytest.mark.parametrize("snr", [15, 25])
def test_named(snr: int) -> None:
    key = PolledFsk.types[0]
    observed = assert_named(key, Certainty.MEASURED, snr_db=snr, detectors=["polled-fsk"])
    hit = evidence(observed, key)
    assert hit and hit.certainty == Certainty.MEASURED
    assert not hit.facts and not hit.content


def cut(x: IQ, rate: int, offset: float = 0, noise: float = 0.05) -> IQ:
    rng = np.random.default_rng(5)
    y = signal.resample_poly(x, rate, RATE) if rate != RATE else x
    y = y * np.exp(2j * np.pi * offset / rate * np.arange(y.size))
    return (y + noise * (rng.normal(size=y.size) + 1j * rng.normal(size=y.size))).astype("c8")


def measure(x: IQ, rate: int) -> bool:
    spans = (Span(0, len(x) / rate),)
    candidate = Candidate(0, -22_500, 22_500, 0, 20, -30, 0.1, spans)
    channel = Channel(candidate, rate, x, spans, 0.0001)
    return bool(list(PolledFsk().examine(channel, Context(0, rate, channel.seconds))))


@pytest.mark.parametrize("rate", [100_000, 200_000, 250_000])
@pytest.mark.parametrize("offset", [-3_000, 0, 3_000])
def test_calls_at_channel_rates(rate: int, offset: float) -> None:
    x = cut(polls(np.random.default_rng(3), 2.5), rate, offset)
    found = list(calls(x, rate))
    assert [bool(w[FIELD].any()) for _, w in found][:4] == [False, False, False, True]
    assert found[0][0] == pytest.approx(0.04, abs=0.001)
    assert np.ptp(np.diff([t for t, _ in found])) < 0.001
    assert measure(x, rate)


@pytest.mark.parametrize(
    "change",
    [
        {"length": 122},
        {"length": 106},
        {"preamble": 15},
        {"baud": 16_000},
        {"blank": False},
        {"fixed": False},
    ],
    ids=lambda c: next(iter(c)),
)
def test_other_layouts(change: dict) -> None:
    x = cut(polls(np.random.default_rng(9), 2.5, **change), 200_000)
    assert not measure(x, 200_000)


def test_controls() -> None:
    rng = np.random.default_rng(21)
    x = cut(polls(rng, 2.5), 200_000)
    assert measure(x, 200_000)
    assert not measure(cut(polls(rng, 0.4), 200_000), 200_000)
    assert not measure(rng.permutation(x), 200_000)
    noise = (rng.normal(size=x.size) + 1j * rng.normal(size=x.size)).astype("c8")
    assert not measure(noise, 200_000)
