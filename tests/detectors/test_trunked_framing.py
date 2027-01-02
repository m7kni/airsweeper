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


@pytest.mark.parametrize("type_id", ["tetrapol", "provoice"])
@pytest.mark.parametrize(
    ("start_s", "seconds", "rate_hz"), [(3.0, 5.0, 250_000), (18.4, 20.0, 100_000)]
)
def test_late_clear_framing(type_id, start_s, seconds, rate_hz):
    generator = generators()[type_id]
    hz = sum(generator.band_hz) // 2
    placements = [Placement(generator, hz, 25, start_s=start_s, seconds=1.5)]
    for seed in range(1, 4):
        observations = analyse(
            placements, hz + 21_123, seconds, seed=seed, rate_hz=rate_hz, detectors=[type_id]
        )
        near = [o for o in observations if o.candidate.low_hz <= hz <= o.candidate.high_hz]
        assert near, "the survey must find the delayed burst first"
        assert not [f.error for o in near for f in o.findings if f.error]
        assert any(
            o.named.type == type_id and o.named.certainty == Certainty.MEASURED for o in near
        ), f"delayed clear framing was not named (seed {seed})"


@pytest.mark.parametrize(("type_id", "offset_hz"), [("tetrapol", 2_000), ("provoice", 2_500)])
def test_short_off_centre_burst(type_id, offset_hz):
    generator = generators()[type_id]
    detector = next(d for d in detectors() if d.name == type_id)
    assert detector.scope == "channel"
    rate = round(generator.rate_hz)
    seconds = 2.0
    noise_power = 0.01
    span = Span(0, seconds)
    candidate = Candidate(0, 999_995_000, 1_000_005_000, 1_000_000_000, 10, -20, 1, (span,))
    for seed in range(1, 4):
        rng = np.random.default_rng(seed)
        count = round(seconds * rate)
        iq = (rng.normal(size=count) + 1j * rng.normal(size=count)).astype(np.complex64)
        iq *= np.sqrt(noise_power / 2)
        burst = generator.make(rng, 0.5)
        turn = np.exp(2j * np.pi * offset_hz * np.arange(burst.size) / rate).astype(np.complex64)
        start = round(0.5 * rate)
        iq[start : start + burst.size] += burst * turn
        channel = Channel(candidate, rate, iq, (span,), noise_power)
        context = Context(candidate.centre_hz, rate, seconds)
        assert [hit.type for hit in detector.examine(channel, context)] == [type_id], seed


@pytest.mark.parametrize(("type_id", "offset_hz"), [("tetrapol", 2_000), ("provoice", 2_500)])
def test_two_short_bursts_at_opposite_offsets(type_id, offset_hz):
    generator = generators()[type_id]
    base = sum(generator.band_hz) // 2
    placements = [
        Placement(generator, base - offset_hz, 25, start_s=0.05, seconds=0.45),
        Placement(generator, base + offset_hz, 25, start_s=0.6, seconds=0.45),
    ]
    for seed in range(1, 4):
        observations = analyse(
            placements, base + 21_123, 2.5, seed=seed, rate_hz=250_000, detectors=[type_id]
        )
        near = [o for o in observations if o.candidate.low_hz <= base <= o.candidate.high_hz]
        assert near, "the survey must find the two bursts first"
        assert not [f.error for o in near for f in o.findings if f.error]
        assert any(
            o.named.type == type_id and o.named.certainty == Certainty.MEASURED for o in near
        ), f"opposite-offset bursts were not named (seed {seed})"


@pytest.mark.parametrize(("type_id", "seconds"), [("tetrapol", 0.12), ("provoice", 0.20)])
def test_clear_framing_across_window_boundary_but_not_recording_gap(type_id, seconds):
    # Put just enough syncs around 2 s, so neither half can name the signal alone.
    generator = generators()[type_id]
    detector = next(d for d in detectors() if d.name == type_id)
    assert detector.scope == "channel"
    rate = round(generator.rate_hz)
    rng = np.random.default_rng(3)
    prefix = np.zeros(round((2 - seconds / 2) * rate), dtype=np.complex64)
    iq = np.concatenate((prefix, generator.make(rng, seconds)))

    def examine(*spans: Span):
        candidate = Candidate(0, 999_995_000, 1_000_005_000, 1_000_000_000, 10, -20, 1, spans)
        channel = Channel(candidate, rate, iq, spans, 1.0)
        return list(detector.examine(channel, Context(candidate.centre_hz, rate, channel.seconds)))

    assert not examine(Span(0, 2), Span(5, 5 + seconds / 2))
    assert [hit.type for hit in examine(Span(0, 2 + seconds / 2))] == [type_id]
    # The same complete burst is still visible if it is in a shorter retained piece.
    assert [hit.type for hit in examine(Span(0, 1.5), Span(5, 5.5 + seconds / 2))] == [type_id]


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
@pytest.mark.parametrize("seconds", [2, 20])
def test_channel_noise_does_not_get_named(type_id, baud, seconds):
    detector = next(d for d in detectors() if d.name == type_id)
    assert detector.scope == "channel"
    rate = baud * 4
    span = Span(0, seconds)
    candidate = Candidate(0, 999_995_000, 1_000_005_000, 1_000_000_000, 10, -20, 1, (span,))
    context = Context(candidate.centre_hz, rate, span.seconds)
    assert detector.wants(candidate)
    for seed in range(16):
        rng = np.random.default_rng(seed)
        # Also challenge the marker logic with random symbols at the exact bit clock.
        shaped = gfsk(random_bits(rng, seconds * baud), 4, rate, baud / 4, 0.5)
        count = seconds * rate
        white = (rng.normal(size=count) + 1j * rng.normal(size=count)).astype(np.complex64)
        for iq in (white, shaped):
            channel = Channel(candidate, rate, iq, (span,), 1.0)
            assert not list(detector.examine(channel, context)), (type_id, seed)
