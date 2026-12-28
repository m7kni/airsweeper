"""Invented CC1101 wake-up and generic packet controls."""

from __future__ import annotations

import numpy as np
import pytest
from scipy import signal

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.detectors.homematic import Homematic
from airsweeper.model import Candidate, Certainty, Evidence, Span
from airsweeper.synth.base import IQ
from airsweeper.synth.homematic import make
from tests.harness import assert_named, evidence


def test_wake_up() -> None:
    observed = assert_named("homematic", Certainty.MEASURED)
    assert observed.named.certainty == Certainty.MEASURED
    hit = evidence(observed, "homematic")
    assert hit and not hit.content and hit.facts == {"preamble_ms": pytest.approx(360, abs=1)}


def test_short_packet_stays_generic() -> None:
    observed = assert_named("e9ca", Certainty.DECODED)
    assert observed.named.type == "e9ca" and not evidence(observed, "homematic")


@pytest.mark.parametrize("rate", [100_000, 240_000])
def test_timing_and_sync(rate: int) -> None:
    rng = np.random.default_rng(18)
    noise = (rng.normal(size=rate) + 1j * rng.normal(size=rate)).astype("c8")

    def read(x: IQ) -> list[Evidence]:
        spans = (Span(0, 1),)
        candidate = Candidate(0, -30000, 30000, 0, 20, -30, 1, spans)
        wave = signal.resample_poly(x, rate, 240_000)
        shifted = wave * np.exp(2j * np.pi * 2100 * np.arange(rate) / rate)
        c = Channel(candidate, rate, (shifted + 0.05 * noise).astype("c8"), spans, 0.005)
        return list(Homematic().examine(c, Context(0, rate, 1)))

    assert read(make(rng, 1))[0].facts == {"preamble_ms": pytest.approx(360, abs=1)}
    assert not read(make(rng, 1, wake_ms=280))
    assert not read(make(rng, 1, wake_ms=410))
    assert not read(make(rng, 1, sync=0xE9CAE9CB))
    assert not read(make(rng, 1, deviation=10_000))
    assert not read(make(rng, 1, deviation=28_000))
    assert not read(np.roll(make(rng, 1, wake_ms=410), -36_000))
    assert not read(np.zeros(240_000, dtype=np.complex64))
