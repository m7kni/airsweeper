"""Mode S and ADS-B, on generated signals only."""

from __future__ import annotations

import numpy as np
import pytest

from airsweeper.catalogue import Observed
from airsweeper.detectors.modes import DETECTORS
from airsweeper.model import Certainty
from airsweeper.synth import generators
from airsweeper.synth.base import IQ, Generator, fm, speech, unit
from airsweeper.synth.scene import Placement, mix
from airsweeper.trial import examine_iq
from tests.harness import analyse, assert_named, evidence

NAMES = [d.name for d in DETECTORS]
HZ = 1_090_000_000
RATE = 24_000


def _am(rng: np.random.Generator, seconds: float) -> IQ:
    return unit(1 + 0.85 * speech(rng, round(seconds * RATE), RATE) + 0j)


def _fm(rng: np.random.Generator, seconds: float) -> IQ:
    return fm(2500 * speech(rng, round(seconds * RATE), RATE), RATE)


def _carrier(rng: np.random.Generator, seconds: float) -> IQ:
    return np.ones(round(seconds * RATE), np.complex64)


def _nothing(observed: tuple[Observed, ...]) -> bool:
    return not any(o.findings for o in observed)


@pytest.mark.parametrize("snr_db", [20.0, 10.0])
@pytest.mark.parametrize("type_id", ["ads-b", "mode-s"])
def test_named(type_id: str, snr_db: float) -> None:
    observed = assert_named(type_id, Certainty.DECODED, snr_db, detectors=NAMES)
    assert observed.named.type == type_id
    assert not observed.named.disputed


def test_named_at_ten_million_samples() -> None:
    observed = assert_named("ads-b", Certainty.DECODED, detectors=NAMES, rate_hz=10_000_000)
    assert observed.named.type == "ads-b"


@pytest.mark.parametrize("rate_hz", [2_000_000, 2_400_000])
def test_receiver_dc_offset_preserves_decoded_frames(rate_hz: int) -> None:
    placed = [Placement(generators()["ads-b"], HZ, 20.0)]
    iq = mix(placed, HZ, rate_hz, 0.5, np.random.default_rng(1))
    iq *= 0.5 / np.abs(iq).max()  # leave headroom for an offset 6 dB below the peak
    counts = []
    for samples in (iq, iq + np.complex64(0.25j)):
        observations = examine_iq(samples, HZ, rate_hz, detectors=NAMES)
        counts.append(
            {
                item.type: item.facts["frames"]
                for observed in observations
                for finding in observed.findings
                if (item := finding.evidence) and item.certainty == Certainty.DECODED
            }
        )
    clean, biased = counts
    assert clean.keys() == {"ads-b", "mode-s"}
    assert biased, "receiver DC offset prevented decoding"
    assert biased == clean


def test_no_address_in_the_result() -> None:
    generator = generators()["ads-b"]
    observed = analyse([Placement(generator, HZ, 20.0)], HZ, 1.0, detectors=NAMES)
    found = [evidence(o, "mode-s") for o in observed]
    assert any(found)
    for item in found:
        assert not any(marker in repr(item) for marker in generator.markers)


def test_noise_is_nothing() -> None:
    assert _nothing(analyse([], HZ, 3.0, seed=3, detectors=NAMES))


@pytest.mark.parametrize(
    "generator",
    [
        Generator("am-voice", RATE, 6_000, (0, 0), _am),
        Generator("nfm-voice", RATE, 11_000, (0, 0), _fm),
        Generator("carrier", RATE, 1_000, (0, 0), _carrier),
        generators()["dme"],
        generators()["uat"],
    ],
    ids=lambda g: g.type,
)
def test_other_signals_are_not_frames(generator: Generator) -> None:
    placed = [Placement(generator, HZ, 25.0)]
    assert _nothing(analyse(placed, HZ, 1.0, seed=4, detectors=NAMES))


def test_nothing_is_read_away_from_1090() -> None:
    placed = [Placement(generators()["ads-b"], 1_030_000_000, 20.0)]
    assert _nothing(analyse(placed, 1_030_000_000, 1.0, detectors=NAMES))
