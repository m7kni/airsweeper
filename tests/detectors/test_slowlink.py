"""Check slow format recognition and the boundary of what it reports."""

from __future__ import annotations

import numpy as np
import pytest

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.detectors.slowlink import SlowLink
from airsweeper.model import Candidate, Certainty, Evidence, Span
from airsweeper.synth.base import IQ
from airsweeper.synth.slowlink import RATE, burst
from tests.harness import assert_named, evidence


def examine(iq: IQ) -> list[Evidence]:
    span = Span(0, len(iq) / RATE)
    candidate = Candidate(0, -3000, 3000, 0, 20, 20, 1, (span,))
    subject = Channel(candidate, RATE, iq, (span,), 1e-6)
    return list(SlowLink().examine(subject, Context(0, RATE, span.stop)))


def test_survey_names_only_the_checked_format() -> None:
    observed = assert_named("slowlink", Certainty.DECODED)
    found = evidence(observed, "slowlink")
    assert found and not found.content
    assert found.facts == {"symbol_ms": pytest.approx(17.92, abs=0.05), "checked": True}


@pytest.mark.parametrize("leading", [False, True])
@pytest.mark.parametrize(("symbol_ms", "deviation"), [(17.76, 2130), (17.92, 2500), (18.1, 2300)])
def test_unequal_edges_and_timing_from_markers(
    leading: bool, symbol_ms: float, deviation: float
) -> None:
    wave = burst(
        np.random.default_rng(1), leading=leading, symbol_ms=symbol_ms, deviation=deviation
    )
    [found] = examine(wave)
    assert found.facts == {"symbol_ms": pytest.approx(symbol_ms, abs=0.05), "checked": True}
    assert examine(np.pad(wave, (0, RATE))) == [found]


@pytest.mark.parametrize("flip", [0, 5, 32, 71, 83, 95])
def test_no_repair_of_markers_or_codeword(flip: int) -> None:
    assert not examine(np.pad(burst(np.random.default_rng(2), flip=flip), 2000))


def test_noise_and_short_inputs() -> None:
    rng = np.random.default_rng(3)
    assert not examine(rng.standard_normal((20 * RATE, 2), np.float32).view(np.complex64).ravel())
    assert not examine(burst(rng)[:RATE])
