"""A channel too slow to test a packet is not evidence of silence."""

import numpy as np

from airsweeper import candidates, diagnostics
from airsweeper.examine import Examiner
from airsweeper.model import Candidate, Certainty, Span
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


def test_refused_second_channel_prevents_recording_wide_claim(tmp_path, monkeypatch):
    hz = 440000000
    placed = Placement(generators()["fsk-length-30k"], hz, 25)
    iq = mix([placed], hz, 500000, 2, np.random.default_rng(27))
    meta = write_scene(tmp_path, "mixed", iq, hz, 500000)
    spans = (Span(0, 2),)
    packet = Candidate(0, hz - 40000, hz + 40000, hz, 20, 25, 1, spans)
    # The two tones are at least 24 kHz apart. A narrower cut is not an
    # attempted check. At 25 kHz they fit, but the sample rate is too low.
    narrow = Candidate(1, hz + 140000, hz + 160000, hz + 150000, 15, 19, 1, spans)
    refused = Candidate(1, hz + 137500, hz + 162500, hz + 150000, 15, 19, 1, spans)
    for cuts, expected, missed in [
        ([packet], Certainty.DECODED, 0),
        ([packet, narrow], Certainty.DECODED, 0),
        ([packet, refused], Certainty.MEASURED, 1),
    ]:
        monkeypatch.setattr(candidates, "find", lambda survey, group=cuts: group)
        with Reader(tmp_path, meta) as source:
            result = Examiner(source, only=["burst-formats"]).run()
        assert result.observations[0].named.type == "fsk-length-30k"
        assert result.observations[0].named.certainty == expected
        assert result.not_examined == missed


def test_empty_supported_cut_and_disabled_reader_are_not_rate_refusals(tmp_path, monkeypatch):
    hz = 440000000
    iq = mix([], hz, 250000, 1, np.random.default_rng(41))
    meta = write_scene(tmp_path, "noise", iq, hz, 250000)
    for width, selected in [(50000, ["burst-formats"]), (10000, [])]:
        candidate = Candidate(0, hz - width // 2, hz + width // 2, hz, 20, 25, 1, (Span(0, 1),))
        monkeypatch.setattr(candidates, "find", lambda survey, c=candidate: [c])
        with Reader(tmp_path, meta) as source:
            examiner = Examiner(source, only=selected)
            result = examiner.run()
        assert result.not_examined == 0 and not result.errors
        assert not examiner.not_examined_windows
        assert result.observations[0].examined and not result.observations[0].findings
