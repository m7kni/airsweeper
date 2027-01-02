"""DECT timing only, using invented short packets and noise."""

from __future__ import annotations

import numpy as np
import pytest

from airsweeper.model import Certainty
from airsweeper.synth import generators
from airsweeper.synth.dect import RATE, beacons
from airsweeper.synth.scene import Placement, resample
from airsweeper.trial import examine_iq
from tests.harness import analyse, assert_named, evidence


@pytest.mark.parametrize("snr", [10, 20])
def test_dect_examiner(snr: int) -> None:
    observed = assert_named("dect", Certainty.MEASURED, snr_db=snr)
    hit = evidence(observed, "dect")
    assert hit and hit.certainty == Certainty.MEASURED
    assert hit.facts == {
        "beacons": sum(round(s.seconds / 0.01) + 1 for s in observed.candidate.spans)
    }
    assert not hit.content
    assert observed.candidate.width_hz == 1_728_000


def test_narrow_signal_between_beacons_remains_visible() -> None:
    rng = np.random.default_rng(2)
    hz = 1_881_792_000
    iq = 0.35 * beacons(rng, 0.35)
    first = np.flatnonzero(iq)[0] / RATE
    iq += 0.04 * (rng.standard_normal(iq.size) + 1j * rng.standard_normal(iq.size))
    # A 2 ms tone halfway between two beacons in the second 100 ms block.
    t = np.arange(iq.size) / RATE
    gap = abs(t - first - 0.145) < 0.001
    iq[gap] += 0.12 * np.exp(2j * np.pi * 450_000 * t[gap])

    observations = examine_iq(iq, hz, RATE, ["dect"])
    (base,) = (o for o in observations if o.named.type == "dect")
    assert base.named.certainty == Certainty.MEASURED
    (tone,) = (o for o in observations if abs(o.candidate.centre_hz - hz - 450_000) < 1000)
    assert tone.candidate.width_hz < 10_000
    assert not tone.inside
    assert tone.examined

    spans = base.candidate.spans
    hit = evidence(base, "dect")
    assert hit and hit.facts == {"beacons": len(spans)}
    assert spans[-1].start > 0.29
    for index, span in enumerate(spans):
        assert span.start == pytest.approx(first + index * 0.01, abs=2e-6)
        assert span.seconds == pytest.approx(96 / 1_152_000)


def test_strong_off_centre_train_survives_channel_filtering() -> None:
    rate = 2_400_000
    x = resample(beacons(np.random.default_rng(32), 0.36), RATE, rate)
    x *= 0.5 * np.exp(-2j * np.pi * 90_000 * np.arange(x.size) / rate)
    observations = examine_iq(x, 1_897_434_000, rate, ["dect"])
    assert [o.candidate.centre_hz for o in observations if o.named.type == "dect"] == [
        1_897_344_000
    ]
    # The same samples cannot prove a carrier clipped by the usable band.
    assert not any(evidence(o, "dect") for o in examine_iq(x, 1_897_644_000, rate, ["dect"]))


def test_only_short_fixed_part_sync_on_repeated_frames() -> None:
    rng = np.random.default_rng(42)
    seconds = 0.35
    n = round(seconds * RATE)
    noise = (0.04 * (rng.standard_normal(n) + 1j * rng.standard_normal(n))).astype("c8")
    turn = np.exp(2j * np.pi * 35_000 * np.arange(n) / RATE).astype("c8")

    def found(x: np.ndarray) -> bool:
        observations = examine_iq(noise + x * turn, 1_881_792_000, RATE, ["dect"])
        return any(evidence(o, "dect") for o in observations)

    assert found(beacons(rng, seconds))
    assert not found(np.zeros_like(noise))
    assert not found(beacons(rng, seconds, sync=0x1675))
    assert not found(beacons(rng, seconds, period=0.009))
    assert not found(beacons(rng, seconds, length=420))
    pair = beacons(rng, seconds)
    pair[RATE // 50 :] = 0
    assert not found(pair)


@pytest.mark.parametrize("start", [0.25, 1.2], ids=["after-first-block", "after-one-second"])
def test_delayed_beacon_train_is_found(start: float) -> None:
    hz = 1_881_792_000
    seconds = start + 0.35
    observations = analyse(
        [Placement(generators()["dect"], hz, 24, start, 0.35)],
        hz,
        seconds,
        rate_hz=RATE,
    )
    matches = [o for o in observations if o.named.type == "dect"]
    assert matches, "delayed DECT beacon train was not named"
    (base,) = matches
    assert base.named.certainty == Certainty.MEASURED
    spans = base.candidate.spans
    assert len(spans) >= 3
    assert spans[0].start >= start
    assert spans[-1].stop <= seconds
    hit = evidence(base, "dect")
    assert hit and hit.facts == {"beacons": len(spans)}
    assert not any(o.named.type == "ook-device" and not o.inside for o in observations), (
        "delayed DECT fragments named as on-off keying"
    )


def test_two_trains_in_one_window_are_both_retained() -> None:
    rng = np.random.default_rng(7)
    hz = 1_881_792_000
    seconds = 0.5
    whole = beacons(rng, seconds)
    first = np.flatnonzero(whole)[0] / RATE
    keep = np.zeros(whole.size, dtype=bool)
    offsets = (0.0, 0.01, 0.02, 0.30, 0.31, 0.32)
    for offset in offsets:
        start = round((first + offset) * RATE)
        keep[start : start + round(0.0002 * RATE)] = True
    iq = whole * keep
    iq += 0.04 * (rng.standard_normal(iq.size) + 1j * rng.standard_normal(iq.size))

    observations = examine_iq(iq, hz, RATE, ["dect"])
    (base,) = (o for o in observations if o.named.type == "dect")
    spans = base.candidate.spans
    assert len(spans) == len(offsets)
    for span, offset in zip(spans, offsets, strict=True):
        assert span.start == pytest.approx(first + offset, abs=2e-6)
    hit = evidence(base, "dect")
    assert hit and hit.facts == {"beacons": len(spans)}
