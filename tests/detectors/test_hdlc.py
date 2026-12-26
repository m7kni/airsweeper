"""AIS and packet radio, on generated signals only."""

from __future__ import annotations

import numpy as np
import pytest

from airsweeper.channel import Channel
from airsweeper.detectors.hdlc import DETECTORS, frames, heard, parse_ax25
from airsweeper.model import Candidate, Certainty, Span
from airsweeper.synth import generators
from airsweeper.synth.base import IQ, Generator, fm, speech, unit
from airsweeper.synth.scene import Placement
from tests.harness import analyse, assert_named, evidence, one

NAMES = [detector.name for detector in DETECTORS]
TYPES = ["ais", "ax25-1200", "aprs", "ax25-9600"]
CENTRE = 150_000_000


def test_heard_keeps_both_edges_of_a_split_transmission() -> None:
    iq = generators()["carrier"].make(np.random.default_rng(3), 0.1)
    spans = (Span(0, 0.1),)
    candidate = Candidate(0, -5000, 5000, 0, 20, 20, 1, spans)
    channel = Channel(candidate, 48_000, iq, spans, 0.001)
    channel.active[:] = False
    assert heard(channel, 1, 0.01).stretches == []
    channel.active[:960] = channel.active[-960:] = True
    # Each end has 959 phase steps and 72 samples of padding towards the gap.
    air = heard(channel, 1, 0.01)
    assert air.stretches == [(0, 1031), (1031, 2062)]
    np.testing.assert_array_equal(air.iq, np.concatenate((iq[:1031], iq[-1032:-1])))


def fm_voice(rng: np.random.Generator, seconds: float) -> IQ:
    return fm(speech(rng, round(seconds * 48_000), 48_000) * 2500, 48_000)


def am_voice(rng: np.random.Generator, seconds: float) -> IQ:
    return unit(1 + 0.8 * speech(rng, round(seconds * 48_000), 48_000) + 0j)


def carrier(rng: np.random.Generator, seconds: float) -> IQ:
    return np.ones(round(seconds * 48_000), np.complex64)


OTHERS = [
    Generator("fm-voice", 48_000, 9_000, (0, 0), fm_voice),
    Generator("am-voice", 48_000, 6_000, (0, 0), am_voice),
    Generator("carrier", 48_000, 1_000, (0, 0), carrier),
]


@pytest.mark.parametrize("type_id", TYPES)
def test_named_at_20_db(type_id: str) -> None:
    observed = assert_named(type_id, Certainty.DECODED, detectors=NAMES)
    assert observed.named.type == type_id
    found = evidence(observed, type_id)
    assert found is not None
    assert found.content == ()
    for marker in generators()[type_id].markers:
        assert marker not in str(dict(found.facts))


@pytest.mark.parametrize("type_id", TYPES)
def test_named_when_weak(type_id: str) -> None:
    assert_named(type_id, Certainty.DECODED, snr_db=12.0, seed=2, detectors=NAMES)


@pytest.mark.parametrize("type_id", TYPES)
def test_text_goes_to_content(type_id: str) -> None:
    placed = [Placement(generators()[type_id], CENTRE + 200_000, 20.0)]
    everything = analyse(placed, CENTRE, 2.5, 1, 2_400_000, NAMES, store_content_for=(type_id,))
    text = [
        line for o in everything for f in o.findings if f.evidence for line in f.evidence.content
    ]
    assert any("TEST1" in line for line in text)


def test_nothing_on_other_signals() -> None:
    sondes = ("rs41", "dfm", "m10", "m20", "imet", "lms6", "meisei")
    signals = [*OTHERS, *(generators()[type_id] for type_id in ("dsc-vhf", *sondes))]
    placed = [
        Placement(signal, CENTRE - 900_000 + 180_000 * place, 20.0)
        for place, signal in enumerate(signals)
    ]
    everything = analyse(placed, CENTRE, 2.5, detectors=NAMES)
    assert len(everything) >= len(signals)
    assert [f for o in everything for f in o.findings] == []


def test_each_only_on_its_own() -> None:
    placed = [
        Placement(generators()[type_id], CENTRE - 600_000 + 300_000 * place, 20.0)
        for place, type_id in enumerate(TYPES)
    ]
    everything = analyse(placed, CENTRE, 2.5, detectors=NAMES)
    for item in placed:
        near = [o for o in everything if abs(o.candidate.centre_hz - item.centre_hz) < 20_000]
        named = {f.evidence.type for o in near for f in o.findings if f.evidence}
        assert named == {item.generator.type}


def test_nothing_on_noise() -> None:
    everything = analyse([], CENTRE, 2.0, detectors=NAMES)
    assert [f for o in everything for f in o.findings] == []


def test_a_burst_too_weak_to_read_gives_no_name() -> None:
    observed, _ = one("ais", snr_db=0.0, detectors=NAMES)
    assert observed is None or observed.named.type is None


def test_random_bits_seldom_make_a_frame() -> None:
    """The estimate in the detector: 3,000 / 8 / 65,536 frames for each 768,000 random bits."""
    levels = np.random.default_rng(1).integers(0, 2, 8_000_000, dtype=np.uint8)
    found = list(frames(levels, 17, 400))
    assert len(found) <= 2
    assert all(parse_ax25(data) is None for _, _, data in found)


def test_addresses_must_be_well_formed() -> None:
    good = bytes(c << 1 for c in b"TEST2 ") + b"\xe0" + bytes(c << 1 for c in b"TEST1 ") + b"\x61"
    packet = parse_ax25(good + b"\x03\xf0>status")
    assert packet is not None
    assert packet.aprs
    plain = parse_ax25(good + b"\x03\xf0plain text")
    assert plain is not None
    assert not plain.aprs
    assert parse_ax25(good[:-1] + b"\x60" + b"\x03\xf0>status") is None
    assert parse_ax25(bytes([good[0] | 1]) + good[1:] + b"\x03\xf0>status") is None
