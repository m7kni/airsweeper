"""One recording-wide decision, including overlapping and failed packet trials."""

import numpy as np
import pytest

from airsweeper import candidates, diagnostics
from airsweeper.model import Candidate, Certainty, Span
from airsweeper.synth.base import bits_of, crc, gfsk
from airsweeper.synth.scene import mix, resample
from airsweeper.telemetry import Job
from airsweeper.trial import examine_iq


def packet(seed, *, damaged=False, short=False, header=0):
    # Invent the body independently of the reader. Only complete terminal
    # octets are trials, including the ones with the wrong check.
    body = np.random.default_rng(seed).integers(256, size=23, dtype=np.uint8)
    reflected = np.unpackbits(body, bitorder="little")
    check = bits_of(crc(reflected, 0x31, 8), 8)[::-1]
    check[-1] ^= int(damaged)
    start = np.unpackbits(np.array([85] * 8 + [45, 212, 25, header], np.uint8))
    bits = np.concatenate([start, np.unpackbits(body), check[:3] if short else check])
    return resample(gfsk(bits, 8, 240000, 18000, 0), 240000, 500000)


def sweep(monkeypatch, groups, *, extra_sample=False, other_width=None):
    centre, rate = 440000000, 500000
    iq = mix([], centre, rate, 2, np.random.default_rng(741))
    if extra_sample:
        iq = np.pad(iq, (0, 1))
    cuts = []
    for index, packets in enumerate(groups):
        offset = (index - 1) * 140000
        hz = centre + offset
        cuts.append(Candidate(index, hz - 40000, hz + 40000, hz, 20, 25, 1, (Span(0, 2),)))
        for i, wave in enumerate(packets):
            start = 50000 + i * 125000
            iq[start : start + wave.size] += (
                0.15 * wave * np.exp(2j * np.pi * offset * np.arange(wave.size) / rate)
            )
    if other_width is not None:
        half = other_width // 2
        cuts.append(
            Candidate(len(groups), centre - half, centre + half, centre, 20, 25, 1, (Span(0, 2),))
        )
    # Control which channels the search hands over. The bank, packet reader,
    # recording-wide decision and naming all run on the same synthetic file.
    monkeypatch.setattr(candidates, "find", lambda survey: cuts)
    observed = examine_iq(iq, centre, rate, ["burst-formats"])
    assert all(not f.error for o in observed for f in o.findings)
    assert len(observed) == len(cuts)
    if other_width is not None:
        observed = [o for o in observed if o.named.type == "fsk-length-30k"]
        assert len(observed) == len(groups)
    assert all(o.named.type == "fsk-length-30k" for o in observed)
    return [o.named.certainty for o in observed]


@pytest.mark.parametrize(
    ("extra_sample", "other_width", "expected"),
    [
        (False, 10000, Certainty.DECODED),
        (True, None, Certainty.DECODED),
        # Wide enough for both tones but too few samples per symbol to check.
        (False, 25000, Certainty.MEASURED),
    ],
)
def test_recording_packet_coverage(monkeypatch, extra_sample, other_width, expected):
    groups = [[packet(i) for i in range(3)]]
    levels = sweep(monkeypatch, groups, extra_sample=extra_sample, other_width=other_width)
    assert levels == [expected], "packet coverage does not match channel bounds"


@pytest.mark.parametrize("failures", [2, 3])
def test_recording_counts_distinct_trials_across_channels(monkeypatch, failures):
    good = [packet(i) for i in range(3)]
    # A passing repeat with only the unprotected header changed, a repeated
    # failure, and an incomplete check cannot change k or n.
    bad = [packet(i + 20, damaged=True) for i in range(failures)]
    groups = [good, [packet(0, header=1), good[1]], [*bad, bad[0], packet(50, short=True)]]
    levels = sweep(monkeypatch, groups)
    expected = Certainty.DECODED if failures == 2 else Certainty.MEASURED
    assert levels[0] == expected, "whole-recording check threshold was not applied"
    assert levels[-1] == Certainty.MEASURED


def test_split_agreements_count_once_and_cannot_promote_an_unchecked_channel(monkeypatch):
    groups = [[packet(1), packet(2)], [packet(1), packet(3)], [packet(4, short=True)]]
    assert sweep(monkeypatch, groups) == [Certainty.DECODED, Certainty.DECODED, Certainty.MEASURED]


def test_recording_can_finish_after_reporting_checks(monkeypatch):
    active = diagnostics.Activity(Job())
    before = diagnostics._current.set(active)
    try:
        assert sweep(monkeypatch, [[packet(i) for i in range(3)]]) == [Certainty.DECODED]
        active.finish()
        assert active.checks["fsk-length-30k"] == 1
    finally:
        diagnostics._current.reset(before)


def test_split_repeats_do_not_make_three_distinct_matches(monkeypatch):
    groups = [[packet(1), packet(2)], [packet(1, header=2), packet(2)], [packet(7, damaged=True)]]
    assert sweep(monkeypatch, groups) == [Certainty.MEASURED] * 3
