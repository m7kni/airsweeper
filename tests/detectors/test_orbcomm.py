"""ORBCOMM sweep through the examiner, on invented baseband only."""

from __future__ import annotations

from dataclasses import replace
from functools import partial

import pytest

from airsweeper.model import Certainty
from airsweeper.synth import generators
from airsweeper.synth.orbcomm import downlink
from airsweeper.synth.scene import Placement
from tests.harness import analyse, assert_named, evidence


def test_orbcomm_broadcast_only() -> None:
    observed = assert_named("orbcomm", Certainty.MEASURED, rate_hz=250_000)
    hit = evidence(observed, "orbcomm")
    assert hit and hit.certainty == Certainty.MEASURED
    assert hit.facts == {"rate": 4800, "frame_ms": 1000, "carries": "data"}
    assert not hit.content


@pytest.mark.parametrize(("interval", "corrupt"), [(4800, True), (4704, False), (24000, False)])
def test_same_rate_needs_two_checked_syncs_one_second_apart(interval: int, corrupt: bool) -> None:
    signal = replace(
        generators()["orbcomm"], make=partial(downlink, interval=interval, corrupt=corrupt)
    )
    observations = analyse(
        [Placement(signal, 137_500_000, 20)],
        137_530_000,
        2.2,
        rate_hz=250_000,
        detectors=["orbcomm"],
    )
    assert any(o.candidate.low_hz <= 137_500_000 <= o.candidate.high_hz for o in observations)
    assert not [f.error for o in observations for f in o.findings if f.error]
    assert not any(evidence(o, "orbcomm") for o in observations)
