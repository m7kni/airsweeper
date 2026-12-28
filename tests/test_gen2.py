"""Timing of an isolated reader Query, before the sweep requires repeats."""

import numpy as np
import pytest

from airsweeper.gen2 import queries
from airsweeper.synth.gen2 import RATE, query


@pytest.mark.parametrize("tari_us", [6.25, 12.5, 25.0])
@pytest.mark.parametrize("mode", ["DSB", "PR-ASK", "SSB"])
def test_single_query(tari_us: float, mode: str) -> None:
    rng = np.random.default_rng(44)
    for damaged in (False, True):
        packet = query(tari_us, mode, damaged=damaged)
        noise = rng.normal(scale=0.015, size=(2, packet.size))
        received = packet + noise[0] + 1j * noise[1]
        results = queries(received, RATE)
        if damaged:
            assert not results
        else:
            ((start, measured),) = results
            # The SSB envelope rounds the edge. Locate it within a quarter of
            # the 12.5 us delimiter following 100 us of carrier.
            assert start * 1e6 / RATE == pytest.approx(100, abs=12.5 / 4)
            assert measured == pytest.approx(tari_us, abs=0.5)


def test_query_needs_ordered_intervals() -> None:
    rng = np.random.default_rng(444)
    for mode in ("DSB", "PR-ASK", "SSB"):
        for tari in (6.25, 12.5, 25.0):
            packet = query(tari, mode)
            for _ in range(20):
                real, imag = rng.normal(scale=0.025, size=(2, packet.size))
                noisy = packet + real + 1j * imag
                assert not queries(noisy[::-1], RATE)
                assert not queries(rng.permutation(noisy), RATE)
                assert not queries(real + 1j * imag, RATE)
