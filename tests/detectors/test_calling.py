"""Generated clear FM calling bursts. Only the frame count may leave the reader."""

import numpy as np
import pytest

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.detectors.calling import Calling
from airsweeper.model import Candidate, Certainty, Span
from airsweeper.synth import calling
from tests.harness import assert_named, evidence


@pytest.mark.parametrize("mode", ["fleetsync", "mdc1200"])
def test_calling_identification(mode):
    result = assert_named(mode, Certainty.DECODED, 20, seconds=3)
    match = evidence(result, mode)
    assert match and not match.content
    assert set(match.facts) == {"frames"}
    count = match.facts["frames"]
    assert isinstance(count, int) and count >= 1


@pytest.mark.parametrize("make", [calling.fleet, calling.mdc])
def test_calling_damage(make):
    for iq in (
        calling.burst(make(1031, True)),
        np.random.default_rng(9).permutation(calling.burst(make(1031))),
    ):
        span = Span(0, len(iq) / 48000)
        candidate = Candidate(0, -4000, 4000, 0, 20, 20, 1, (span,))
        subject = Channel(candidate, 48000, iq, (span,), 0)
        assert not list(Calling().examine(subject, Context(0, 48000, span.stop)))
