"""Checked threefold SF5 on invented samples only."""

import numpy as np
import pytest

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.detectors.widechirp import WideChirp
from airsweeper.model import Candidate, Certainty, Span
from airsweeper.synth.base import IQ, Generator
from airsweeper.synth.scene import Placement
from airsweeper.synth.widechirp import packet, transmissions
from tests import harness


def _read(iq: IQ):
    seconds = len(iq) / 750_000
    spans = (Span(0, seconds),)
    candidate = Candidate(1, -187_500, 187_500, 0, 15, 20, 1, spans)
    channel = Channel(candidate, 750_000, iq, spans, 0.01)
    return list(WideChirp().examine(channel, Context(0, 750_000, seconds)))


def test_survey_names_one_checked_signal() -> None:
    seen = harness.assert_named(
        "lora-sf5-threefold", Certainty.DECODED, detectors=["lora", "widechirp"]
    )
    assert seen.named.type == "lora-sf5-threefold"


@pytest.mark.parametrize("length", [16, 57])
@pytest.mark.parametrize("delay", [0, 23, 96, 153, 191])
def test_only_framing_facts(length: int, delay: int) -> None:
    iq = np.pad(packet(list(range(length))), (delay, 400))
    iq *= np.exp(2j * np.pi * 7250 * np.arange(iq.size) / 750_000)
    (hit,) = _read(iq)
    assert hit.type == "lora-sf5-threefold"
    assert hit.certainty == Certainty.DECODED
    assert hit.facts == {
        "factor": 5,
        "clock": 125_000,
        "sweep": 375_000,
        "payload_bytes": length,
        "checks_passed": True,
    }
    assert hit.content == () and hit.candidate is None


@pytest.mark.parametrize(
    "fault",
    [
        "first-down",
        "second-down",
        "wrong-down",
        "unshifted",
        "sync",
        "header-parity",
        "header-check",
        "payload-parity",
        "damage",
        "crc",
    ],
)
def test_no_repairs(fault: str) -> None:
    assert not _read(packet(list(range(16)), fault=fault))


@pytest.mark.parametrize("offset", [-6000, 6000])
@pytest.mark.parametrize("edge", [-0.012, 0.010])
def test_burst_edge_is_not_the_symbol_clock(offset: int, edge: float) -> None:
    iq = np.pad(packet(list(range(57))), (15043, 15000))
    iq *= np.exp(2j * np.pi * offset * np.arange(iq.size) / 750_000)
    seconds = len(iq) / 750_000
    spans = (Span(0.02 + edge, seconds - 0.02),)
    candidate = Candidate(1, -177_500, 177_500, 0, 15, 20, 1, spans)
    channel = Channel(candidate, 750_000, iq, (Span(0, seconds),), 0.01)
    (hit,) = WideChirp().examine(channel, Context(0, 750_000, seconds))
    assert hit.facts["payload_bytes"] == 57


def test_single_bursts_through_examiner() -> None:
    def single(rng: np.random.Generator, seconds: float) -> IQ:
        out = np.zeros(round(750_000 * seconds), np.complex64)
        start = int(rng.integers(0, 45000))
        body = rng.integers(0, 256, int(rng.choice([16, 57]))).tolist()
        frame = packet(body)
        out[start : start + frame.size] = frame
        return out

    wave = Generator("lora-sf5-threefold", 750_000, 375_000, (0, 0), single)
    decoded = 0
    for seed in range(25):
        hz = 868_100_000 + (6000 if seed % 2 else -6000)
        seen = harness.analyse(
            [Placement(wave, hz, 12.0)],
            868_400_000,
            0.4,
            seed=seed,
            rate_hz=1_200_000,
            detectors=["widechirp", "lora"],
        )
        assert not any(f.error for o in seen for f in o.findings)
        decoded += any(
            o.named.type == "lora-sf5-threefold" and o.named.certainty == Certainty.DECODED
            for o in seen
        )
    assert decoded >= 20


def test_noise_truncation_and_other_lengths() -> None:
    noise = (
        np.random.default_rng(5)
        .standard_normal((40_000, 2), dtype=np.float32)
        .view(np.complex64)
        .ravel()
    )
    assert not _read(noise)
    assert not _read(packet(list(range(57)))[:-192])
    assert not _read(packet(list(range(24))))


def test_ordinary_does_not_create_a_second_transmitter() -> None:
    body = list(range(16))
    ordinary = packet(body, ordinary=True)
    assert not _read(ordinary)
    (hit,) = _read(packet(body) + ordinary)
    assert hit.type == "lora-sf5-threefold"
    assert hit.candidate is None and hit.facts["payload_bytes"] == 16


def test_both_sweeps_on_one_channel_give_one_name() -> None:
    def together(rng: np.random.Generator, seconds: float) -> IQ:
        return transmissions(rng, seconds, together=True)

    wave = Generator("lora-sf5-threefold", 750_000, 375_000, (0, 0), together)
    seen = harness.analyse(
        [Placement(wave, 868_100_000, 25.0)], 868_400_000, 1.0, detectors=["lora", "widechirp"]
    )
    assert [o.named.type for o in seen if o.named.type] == ["lora-sf5-threefold"]
