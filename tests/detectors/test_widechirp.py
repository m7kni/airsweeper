"""Checked threefold SF5 on invented samples only."""

from contextlib import closing
from pathlib import Path

import numpy as np
import pytest

from airsweeper.analyse import Analyser
from airsweeper.channel import Channel
from airsweeper.config import Config
from airsweeper.detectors.base import Context
from airsweeper.detectors.widechirp import WideChirp
from airsweeper.model import Candidate, Certainty, Span
from airsweeper.storage import Folder
from airsweeper.synth.base import IQ, Generator
from airsweeper.synth.scene import Placement, mix, write_scene
from airsweeper.synth.widechirp import packet, transmissions
from airsweeper.taxonomy import load
from tests import harness
from tests.test_catalogue import analysed, heard


def _read(iq: IQ):
    seconds = len(iq) / 750_000
    spans = (Span(0, seconds),)
    candidate = Candidate(1, -187_500, 187_500, 0, 15, 20, 1, spans)
    channel = Channel(candidate, 750_000, iq, spans, 0.01, centre_hz=200_000_000)
    return list(WideChirp().examine(channel, Context(0, 750_000, seconds)))


@pytest.mark.parametrize("mirrored", [False, True])
def test_survey_names_one_checked_image(mirrored: bool) -> None:
    def copy(rng: np.random.Generator, seconds: float) -> IQ:
        iq = transmissions(rng, seconds)
        return iq.conj() if mirrored else iq

    wave = Generator("image", 750_000, 375_000, (0, 0), copy)
    seen = harness.analyse(
        [Placement(wave, 868_100_000, 20.0)], 868_400_000, 1.0, detectors=["lora", "widechirp"]
    )
    assert [(o.named.type, o.named.certainty) for o in seen if o.named.type] == [
        ("image", Certainty.MEASURED)
    ]


@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("length", [16, 57])
@pytest.mark.parametrize("delay", [0, 23, 96, 153, 191])
def test_image_frequency(sign: int, length: int, delay: int) -> None:
    iq = np.pad(packet(list(range(length))), (delay, 400))
    iq *= np.exp(2j * np.pi * 7250 * np.arange(iq.size) / 750_000)
    (hit,) = _read(iq if sign == 1 else iq.conj())
    assert hit.type == "image"
    assert hit.certainty == Certainty.MEASURED
    assert hit.facts == {
        "order": 3,
        "measured_frequency_hz": pytest.approx(200_000_000 + sign * 7250, abs=250),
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
    assert hit.facts["measured_frequency_hz"] == pytest.approx(offset, abs=250)


def test_single_bursts_through_examiner() -> None:
    def single(rng: np.random.Generator, seconds: float) -> IQ:
        out = np.zeros(round(750_000 * seconds), np.complex64)
        start = int(rng.integers(0, 45000))
        body = rng.integers(0, 256, int(rng.choice([16, 57]))).tolist()
        frame = packet(body)
        out[start : start + frame.size] = frame
        return out

    wave = Generator("image", 750_000, 375_000, (0, 0), single)
    identified = 0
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
        identified += any(
            o.named.type == "image" and o.named.certainty == Certainty.MEASURED for o in seen
        )
    assert identified >= 20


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
    assert hit.type == "image"
    assert hit.candidate is None and hit.facts["order"] == 3


def test_both_sweeps_on_one_channel_give_one_name() -> None:
    def together(rng: np.random.Generator, seconds: float) -> IQ:
        return transmissions(rng, seconds, together=True)

    wave = Generator("image", 750_000, 375_000, (0, 0), together)
    seen = harness.analyse(
        [Placement(wave, 868_100_000, 25.0)], 868_400_000, 1.0, detectors=["lora", "widechirp"]
    )
    assert [o.named.type for o in seen if o.named.type] == ["image"]


def test_reanalyse_old_threefold_observation(tmp_path: Path) -> None:
    folder = Folder(tmp_path)
    folder.make()
    wave = Generator("image", 750_000, 375_000, (0, 0), transmissions)
    iq = mix(
        [Placement(wave, 868_100_000, 20.0)], 868_400_000, 2_400_000, 1.0, np.random.default_rng(1)
    )
    meta = write_scene(folder.recordings, "copy", iq, 868_400_000, 2_400_000)
    with closing(Analyser(folder, Config())) as analyser:
        catalogue = analyser.catalogue
        visit = catalogue.add_recording(meta, iq.nbytes)
        old = "lora-sf5-threefold"
        catalogue.store(
            visit, analysed(heard(868_100_000, old, 375_000, Certainty.DECODED)), recompute=False
        )
        analyser.run(once=True)
        assert [r["type"] for r in catalogue.rows("SELECT type FROM signal")] == [old]

        assert load()[old].kind == "artefact"
        assert load().is_a(old, "image")
        assert load()[old].recognition == "none"

        catalogue.set_state(visit, "ready")
        analyser.run(once=True)
        assert catalogue.count("done") == 1
        assert [
            r["type"] for r in catalogue.rows("SELECT type FROM observation WHERE type IS NOT NULL")
        ] == ["image"]
        assert [
            r["type"] for r in catalogue.rows("SELECT type FROM signal WHERE type IS NOT NULL")
        ] == ["image"]
