"""A channel too slow to test a packet is not evidence of silence."""

import numpy as np

from airsweeper import diagnostics
from airsweeper.examine import Examiner
from airsweeper.sigmf import Reader
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement, mix, write_scene


def test_report_packet_windows_below_rate(tmp_path, monkeypatch):
    gen = generators()["fsk-length-30k"]
    placed = Placement(gen, 433500000, 17, 2, 0.1)
    iq = mix([placed], 433500000, 80000, 4, np.random.default_rng(13))
    meta = write_scene(tmp_path, "slow", iq, 433500000, 80000)
    events = []
    monkeypatch.setattr(diagnostics, "log", lambda event, reason: events.append((event, reason)))
    with Reader(tmp_path, meta) as source:
        examiner = Examiner(source, only=["burst-formats"])
        result = examiner.run()
    (observed,) = result.observations
    assert not observed.inside and not result.errors
    assert result.not_examined == 1, "rate refusal was recorded as silence"
    assert not observed.examined
    assert examiner.not_examined_windows == {"fsk-length-30k": 4}
    assert ("skip", "SampleRateError") in events
