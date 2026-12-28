"""A channel with a higher floor of its own must not fill the store with noise rows."""

import math

import numpy as np
import pytest

from airsweeper.harvest import decode, parse
from airsweeper.synth.base import Generator
from airsweeper.synth.scene import Placement
from tests.helpers import record, tone

CENTRE = 200_000_000
RATE = 200_000
WIDTH = 12_500


def hiss():
    """Noise over the whole channel and a little beyond it."""

    def make(rng, seconds):
        size = round(seconds * 48_000)
        iq = rng.standard_normal((size, 2), np.float32).view(np.complex64)[:, 0]
        return iq / np.sqrt(np.float32(2))

    return Generator("hiss", 48_000, 48_000, (0, 0), make)


def burst(ratio, start, seconds):
    """A tone with this many times the band noise that the channel holds."""
    return Placement(
        tone(), CENTRE, 10 * math.log10(ratio * WIDTH / 1000), start_s=start, seconds=seconds
    )


RAISED = Placement(hiss(), CENTRE, 1)  # with the band noise, a floor of 2.26 times that noise


@pytest.mark.parametrize(
    ("placements", "expected"),
    [
        pytest.param([RAISED], [], id="raised-floor"),
        pytest.param(
            [RAISED, burst(8, 0.5, 0.04), burst(80, 1.2, 0.04)],
            [(0.5, 0.04, 6.6), (1.2, 0.04, 15.6)],
            id="bursts-over-raised-floor",
        ),
        pytest.param([burst(3, 0.5, 0.02)], [(0.5, 0.02, 6.0)], id="weak-short-burst"),
        pytest.param(
            [burst(4, 0, 0.8), burst(4, 0.85, 0.75), burst(4, 1.65, 0.35)],
            [(0, 0.8, 7.0), (0.85, 0.75, 7.0), (1.65, 0.35, 7.0)],
            id="nearly-always-on",
        ),
    ],
)
def test_burst_rows_follow_the_channel_floor(tmp_path, placements, expected):
    meta, source = record(tmp_path, placements, seconds=2, centre_hz=CENTRE, rate_hz=RATE)
    source.close()
    requests = parse([f"{CENTRE}:{WIDTH}:observe"])
    path = (tmp_path / meta.file).with_suffix(".sigmf-meta")
    rows, errors, _, _ = decode.scan(
        decode.Work(path, meta, requests, 0, False, tmp_path, True), None
    )
    assert not errors
    found = [
        row
        for kind, row in rows[requests[0], 0].output
        if kind == "observations" and row["timing"] == "energy"
    ]
    assert [row["sample_offset"] / RATE for row in found] == pytest.approx(
        [start for start, _, _ in expected], abs=0.011
    )
    assert [row["duration_s"] for row in found] == pytest.approx(
        [seconds for _, seconds, _ in expected], abs=0.016
    )
    # Each row has the strength of its own burst over the floor, not the mean of the window.
    # The 5 ms steps at its edges can take up to 1 dB off a short burst.
    assert [row["snr_db"] for row in found] == pytest.approx([snr for *_, snr in expected], abs=1.5)
