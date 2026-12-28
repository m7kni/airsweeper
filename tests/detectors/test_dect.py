"""DECT timing only, using invented short packets and noise."""

from __future__ import annotations

import numpy as np
import pytest

from airsweeper.model import Certainty
from airsweeper.synth.dect import RATE, beacons
from airsweeper.synth.scene import resample
from airsweeper.trial import examine_iq
from tests.harness import assert_named, evidence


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
