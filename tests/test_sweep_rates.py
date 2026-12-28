"""Sweep channel rate contract, using invented recordings only."""

import numpy as np

from airsweeper import listen_pulses
from airsweeper.model import Certainty
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement, mix
from airsweeper.trial import examine_iq


def test_sweep_keeps_a_short_packet_seen_as_split_tones():
    # One packet in four seconds of tilted noise. The survey resolves the
    # centre and outer tones separately, not the whole modulated width.
    gen = generators()["fsk-length-30k"]
    placed = Placement(gen, 433500000, 12, 2, 0.1)
    iq = mix([placed], 433450000, 250000, 4, np.random.default_rng(13))
    centred = iq * np.exp(-2j * np.pi * 0.2 * np.arange(iq.size))
    (row,) = listen_pulses.read(centred, 250000, "fsk-30000")
    assert row[2]["certainty"] == "measured"

    observed = examine_iq(iq, 433450000, 250000, ["burst-formats"])
    middle = [o for o in observed if abs(o.candidate.centre_hz - 433500000) < 8000]
    assert middle and all(o.examined and not o.inside for o in middle)
    assert all(not f.error for o in middle for f in o.findings)
    assert any(o.named.type == "fsk-length-30k" for o in middle), "sweep lost a readable packet"
    assert all(o.named.certainty <= Certainty.MEASURED for o in middle)
