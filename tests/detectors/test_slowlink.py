"""Check slow format recognition and the boundary of what it reports."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.detectors.slowlink import SlowLink
from airsweeper.harvest import decode, events
from airsweeper.listen_fields import packets
from airsweeper.model import Candidate, Certainty, Evidence, Span
from airsweeper.synth.base import IQ
from airsweeper.synth.scene import write_scene
from airsweeper.synth.slowlink import RATE, burst
from tests.harness import assert_named, evidence


def examine(iq: IQ) -> list[Evidence]:
    span = Span(0, len(iq) / RATE)
    candidate = Candidate(0, -3000, 3000, 0, 20, 20, 1, (span,))
    subject = Channel(candidate, RATE, iq, (span,), 1e-6)
    return list(SlowLink().examine(subject, Context(0, RATE, span.stop)))


def test_survey_drops_words_by_default() -> None:
    observed = assert_named("slowlink", Certainty.DECODED)
    found = evidence(observed, "slowlink")
    assert found and not found.content
    assert found.facts == {"symbol_ms": pytest.approx(17.92, abs=0.05), "checked": True}


@pytest.mark.parametrize("leading", [False, True])
@pytest.mark.parametrize(("symbol_ms", "deviation"), [(17.76, 2130), (17.92, 2500), (18.1, 2300)])
def test_unequal_edges_and_timing_from_markers(
    leading: bool, symbol_ms: float, deviation: float
) -> None:
    wave = burst(
        np.random.default_rng(1), leading=leading, symbol_ms=symbol_ms, deviation=deviation
    )
    [found] = examine(wave)
    assert found.facts == {"symbol_ms": pytest.approx(symbol_ms, abs=0.05), "checked": True}
    assert examine(np.pad(wave, (0, RATE))) == [found]


WORD = "110011010101110110101110101111111010101000000101111101110100001"


@pytest.mark.parametrize("flip", [0, 5, 83, 95])
@pytest.mark.parametrize("leading", [True, False])
def test_either_marker_sets_polarity(flip: int, leading: bool) -> None:
    wave = burst(np.random.default_rng(1), flip=flip, leading=leading)
    expected = {"words_by_start_bit": {"17" if leading else "16": WORD}, "ambiguous": False}
    for iq in (wave, wave.conj()):
        [found] = examine(iq)
        assert json.loads(found.content[0]) == expected
        [(_, check, item)] = packets(iq, RATE, "slowlink")
        assert check == "BCH(63,39)"
        assert item == expected


def test_repeated_ambiguous_frames_and_missing_marker() -> None:
    # Flipping the spare bit copies the first bit and makes a cyclic shift.
    wave = burst(np.random.default_rng(1), flip=79)
    expected = {"16": WORD, "17": WORD[1:] + WORD[0]}
    first, second = packets(np.concatenate([wave, wave]), RATE, "slowlink")
    assert second[0] - first[0] == pytest.approx(len(wave) / RATE, abs=0.01)
    for _, _, item in (first, second):
        assert item == {"words_by_start_bit": expected, "ambiguous": True}
    marker = round(16 * 0.01792 * RATE)
    for cut in (wave[marker:], wave[:-marker]):
        [found] = examine(cut)
        assert json.loads(found.content[0])["words_by_start_bit"] == expected
    assert not examine(wave[marker:-marker])


@pytest.mark.parametrize("flip", [32, 71])
def test_no_repair_of_codeword(flip: int) -> None:
    assert not examine(np.pad(burst(np.random.default_rng(2), flip=flip), 2000))


def test_noise_and_short_inputs() -> None:
    rng = np.random.default_rng(3)
    assert not examine(rng.standard_normal((20 * RATE, 2), np.float32).view(np.complex64).ravel())
    assert not examine(burst(rng)[:RATE])


def test_packet_retention(tmp_path: Path) -> None:
    wave = burst(np.random.default_rng(1), flip=0)
    meta = write_scene(tmp_path, "invented", wave, 164175000, RATE)
    span = Span(0, len(wave) / RATE)
    candidate = Candidate(0, -3000, 3000, 0, 20, 20, 1, (span,))
    channel = Channel(candidate, RATE, wave, (span,), 1e-6)
    assert decode.reader_version("packet-slowlink") == 1
    for retain in (False, True):
        [(kind, row)], _ = events.packets(meta, channel, "packet-slowlink", retain)
        assert kind == "messages" and row["passed"]
        assert row["decoded"] == (
            {"words_by_start_bit": {"16": WORD}, "ambiguous": False} if retain else {}
        )


def test_fractional_tick_at_end_of_cut() -> None:
    # The last tick rounds up to the first sample outside the discriminator.
    rate = 32000
    size = 1 + int(np.ceil(1301 * 35.84))
    assert not list(packets(np.zeros(size, np.complex64), rate, "slowlink"))


@pytest.mark.parametrize("leading", [False, True])
def test_checked_word_without_spare_cell(leading: bool) -> None:
    wave = burst(np.random.default_rng(1), leading=leading)
    trim = round(17 * 0.01792 * RATE)
    cut = wave[trim:] if leading else wave[:-trim]
    [found] = examine(cut)
    assert json.loads(found.content[0])["words_by_start_bit"] == {"17" if leading else "16": WORD}
