"""Only invented bursts, including deliberately broken ones."""

from __future__ import annotations

from dataclasses import replace
from functools import partial

import numpy as np
import pytest

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.detectors.qam_packet import QamPacket
from airsweeper.model import Candidate, Certainty, Evidence, Span
from airsweeper.synth import generators, qam_packet
from airsweeper.synth.scene import Placement, mix
from airsweeper.synth.srd import repeat
from tests import harness

NAME = "qam-packet-10k"


def _examine(
    *, snr_db: float = 20, offset_hz: int = 300, seconds: float = 1.0, seed: int = 5, **burst
) -> list[Evidence]:
    make = partial(
        repeat,
        rate_hz=qam_packet.RATE,
        burst=partial(qam_packet.frame, **burst),
        pause_s=(0.02, 0.05),
    )
    wave = replace(generators()[NAME], make=make)
    spans = (Span(0, seconds),)
    candidate = Candidate(0, -6000, 6000, 0, snr_db, -30, 1, spans)
    places = [Placement(wave, offset_hz, snr_db)] if burst else []
    iq = mix(places, 0, 25_000, seconds, np.random.default_rng(seed))
    channel = Channel(candidate, 25_000, iq, spans, 1e-4)
    return list(QamPacket().examine(channel, Context(0, 25_000, seconds)))


def test_named_through_the_search() -> None:
    seen = harness.assert_named(NAME, Certainty.DECODED, rate_hz=400_000, detectors=["qam-packet"])
    hit = harness.evidence(seen, NAME)
    assert hit and not hit.content
    assert "frame_hex" not in hit.facts
    assert hit.facts["check"] == "BCH(127,71)"
    # The generator puts 40 to 109 bytes in a coded frame.
    assert 40 <= int(hit.facts["bytes"]) < 110
    assert int(hit.facts["bursts"]) >= int(hit.facts["frames"]) >= 1


@pytest.mark.parametrize("data", [16, 57, 64, 102, 200])
@pytest.mark.parametrize("offset_hz", [-900, 0, 900])
def test_length_of_coded_frames(data: int, offset_hz: int) -> None:
    (hit,) = _examine(data=data, offset_hz=offset_hz)
    assert hit.certainty == Certainty.DECODED
    assert hit.facts["bytes"] == data


@pytest.mark.parametrize("seed", range(4))
def test_repairs_errors_in_weak_frames(seed: int) -> None:
    (hit,) = _examine(data=64, snr_db=10, seed=seed)
    assert hit.certainty == Certainty.DECODED and hit.facts["bytes"] == 64


@pytest.mark.parametrize(
    "burst", [{"qam": True, "fault": "crc"}, {"fault": "parity"}, {"fault": "scrambler"}]
)
def test_training_without_a_passing_code_is_only_measured(burst: dict) -> None:
    (hit,) = _examine(data=64, **burst)
    assert hit.certainty == Certainty.MEASURED
    assert set(hit.facts) == {"bursts"} and int(hit.facts["bursts"]) >= 3


@pytest.mark.parametrize("qam", [16, True])
def test_uncoded_crc_passes_as_decoded(qam: bool | int) -> None:
    (hit,) = _examine(data=64, qam=qam, snr_db=30)
    assert hit.certainty == Certainty.DECODED
    assert hit.facts["check"] == "CRC-16/X-25"
    assert hit.facts["bytes"] == 64


@pytest.mark.parametrize("fault", ["mirror", "carrier"])
def test_the_sync_word_itself_must_fit(fault: str) -> None:
    """Most of the training is a steady carrier, which other keyed signals have as well."""
    assert not _examine(data=64, fault=fault)


def test_noise() -> None:
    assert not _examine()


def test_two_bursts_without_a_code_are_too_few() -> None:
    # A burst lasts about 15 ms and the first starts at 50 ms, so few fit in the time.
    assert not _examine(data=64, qam=True, seconds=0.1)
