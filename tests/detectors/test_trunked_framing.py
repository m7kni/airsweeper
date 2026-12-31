"""Clear sync only, through the sweep and on noise forced through the channel detector."""

from __future__ import annotations

from dataclasses import replace
from functools import partial

import numpy as np
import pytest

from airsweeper.channel import Channel
from airsweeper.detectors import detectors
from airsweeper.detectors.base import Context
from airsweeper.model import Candidate, Certainty, Span
from airsweeper.synth import generators
from airsweeper.synth.base import gfsk, random_bits
from airsweeper.synth.scene import Placement
from airsweeper.synth.trunked_framing import provoice, tetrapol
from tests.harness import analyse, assert_named, evidence


@pytest.mark.parametrize(
    ("type_id", "facts"),
    [("tetrapol", {"frame_ms": 20}), ("provoice", {"syncs": 8, "carries": "voice"})],
)
def test_clear_framing_only(type_id, facts):
    observed = assert_named(type_id, Certainty.MEASURED, rate_hz=250_000)
    hit = evidence(observed, type_id)
    assert hit is not None
    assert hit.certainty == Certainty.MEASURED
    assert hit.facts == facts
    assert not hit.content


@pytest.mark.parametrize(
    ("type_id", "make"),
    [
        ("tetrapol", partial(tetrapol, damaged=True)),
        ("tetrapol", partial(tetrapol, interval=161)),
        ("provoice", partial(provoice, damaged=True)),
        ("provoice", partial(provoice, single=True)),
    ],
    ids=["tetrapol-damaged", "tetrapol-cadence", "provoice-damaged", "provoice-one"],
)
def test_damaged_and_near_miss(type_id, make):
    generator = generators()[type_id]
    mimic = replace(generator, make=make)
    hz = sum(generator.band_hz) // 2
    observations = analyse(
        [Placement(mimic, hz, 25)], hz + 21_000, 1.0, rate_hz=250_000, detectors=[type_id]
    )
    assert any(o.candidate.low_hz <= hz <= o.candidate.high_hz for o in observations)
    assert not [f.error for o in observations for f in o.findings if f.error]
    assert not any(evidence(o, type_id) for o in observations)


def test_edacs_control_is_not_provoice():
    observed = assert_named("edacs", Certainty.MEASURED, rate_hz=250_000)
    assert evidence(observed, "provoice") is None


@pytest.mark.parametrize(("type_id", "baud"), [("tetrapol", 8_000), ("provoice", 9_600)])
def test_channel_noise_does_not_get_named(type_id, baud):
    detector = next(d for d in detectors() if d.name == type_id)
    assert detector.scope == "channel"
    rate = baud * 4
    span = Span(0, 2)
    candidate = Candidate(0, 999_995_000, 1_000_005_000, 1_000_000_000, 10, -20, 1, (span,))
    context = Context(candidate.centre_hz, rate, span.seconds)
    assert detector.wants(candidate)
    for seed in range(16):
        rng = np.random.default_rng(seed)
        # Also challenge the marker logic with random symbols at the exact bit clock.
        shaped = gfsk(random_bits(rng, 2 * baud), 4, rate, baud / 4, 0.5)
        white = (rng.normal(size=2 * rate) + 1j * rng.normal(size=2 * rate)).astype(np.complex64)
        for iq in (white, shaped):
            channel = Channel(candidate, rate, iq, (span,), 1.0)
            assert not list(detector.examine(channel, context)), (type_id, seed)
