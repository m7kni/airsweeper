"""Keyed data and signalling alone do not establish narrow FM speech."""

import numpy as np
import pytest

from airsweeper.detectors.analogue import speech
from airsweeper.model import Certainty
from airsweeper.synth import hdlc, telemetry, tones
from airsweeper.synth.analogue import access_tone, nfm
from airsweeper.synth.base import Generator, fm, random_bits
from airsweeper.synth.scene import Placement
from tests.harness import analyse, evidence, one


def _binary_data(frames: int) -> np.ndarray:
    bits = random_bits(np.random.default_rng(8), frames * 256)
    return 100 * (2 * bits.astype(float) - 1)


def test_mask_cannot_create_a_positive() -> None:
    # A single gain change in a binary test stream can pass the rhythm test.
    # Removing a dominant fixed tone must not promote the whole cut.
    data = _binary_data(392)
    data[: data.size // 2] *= 4
    tone = tones._five_tone("0", (1500,), 233 * 0.032)[::6]
    cut = np.r_[2000 * tone, data]
    assert speech(data, "rising").margin_db >= 0
    assert speech(cut, "rising").margin_db < 0
    assert speech(cut, "rising", reject_signalling=True).margin_db < 0, "mask created a positive"

    # With a weaker tone both judgements pass. Do not discard the original
    # verdict or increase its score on the strength of the remaining data.
    weaker = np.r_[100 * tone, data]
    original = speech(weaker, "rising")
    assert original.margin_db >= 0
    assert speech(weaker, "rising", reject_signalling=True) == original


@pytest.mark.parametrize("removed", [6, 11, 12])
def test_mask_fraction_boundary(removed: int) -> None:
    # A stepped test signal followed by fixed-level binary data. At exactly
    # one tenth, the remaining frames must independently support a positive.
    start = tones._five_tone("012", (1000, 1500, 2000), 0.128)[::6][: removed * 256]
    data = _binary_data(120 - removed)
    cut = np.r_[600 * start, data]
    original = speech(cut, "rising")
    assert original.margin_db >= 0
    assert speech(data, "rising").margin_db < 0
    result = speech(cut, "rising", reject_signalling=True)
    if removed < 12:
        assert result == original, "small mask changed the original verdict"
    else:
        assert result.margin_db < 0


@pytest.mark.parametrize("prefix", ["steps", "packet"])
def test_signalling_prefix_keeps_quieter_data(prefix: str) -> None:
    rng = np.random.default_rng(4)
    # Broadband binary data at a constant level, not a voice fixture. Align the
    # boundary with a 32 ms frame so no frame contains both transmissions.
    data = 100 * (2 * random_bits(rng, 8000).astype(float) - 1)
    if prefix == "steps":
        start = 2000 * tones._five_tone(tones.CALLED, tones.CCIR, 0.096)[::6]
    else:
        iq = hdlc.bell202(rng, random_bits(rng, 576))
        start = np.angle(iq[1::6] * iq[::6].conj()) * hdlc.RATE / (2 * np.pi)
    expected = speech(data, "rising")
    assert expected.active_s > 0.9
    assert speech(data, "rising", reject_signalling=True) == expected
    measured = speech(np.r_[start, data], "rising", reject_signalling=True)
    assert measured.active_s == expected.active_s, "signalling masked quieter data"
    assert measured == expected


@pytest.mark.parametrize("mode", ["aprs", "ax25-1200"])
@pytest.mark.parametrize(("snr", "seeds"), [(6, 10), (18, 3)])
def test_packet_bursts_are_not_voice(mode: str, snr: int, seeds: int) -> None:
    # At high SNR, exact off-air zeros can dominate after removing the bursts.
    mistaken = []
    for seed in range(seeds):
        observed, found = one(mode, snr, seed=seed, detectors=["nfm-voice"])
        assert observed is not None
        assert not [f.error for o in found for f in o.findings if f.error]
        if any(evidence(o, "nfm-voice") for o in found):
            mistaken.append(seed)
    assert not mistaken, f"voice evidence on {mode} seeds {mistaken}"


@pytest.mark.parametrize(
    ("mode", "table", "duration"),
    [
        ("ccir", tones.CCIR, 0.1),
        ("zvei", tones.ZVEI, 0.07),
        ("eea", tones.EEA, 0.04),
        (None, (440, 690, 810, 1310, 2530), 0.08),
    ],
)
@pytest.mark.parametrize("access", [False, True])
def test_stepped_tones_are_not_voice(
    mode: str | None, table: tuple[int, ...], duration: float, access: bool
) -> None:
    def make(rng: np.random.Generator, seconds: float) -> np.ndarray:
        # Use just the tones, with unmodulated gaps instead of the mixed call fixture.
        digits = tones.CALLED if mode else "01234"
        call = tones._five_tone(digits, table, duration)
        count = round(seconds * tones.RATE)
        deviation = 2000 * np.resize(np.r_[np.zeros(7200), call], count)
        if access:
            deviation += 350 * access_tone(rng, count, "ctcss")
        return fm(deviation, tones.RATE)

    source = Generator("steps", tones.RATE, 5500, (0, 0), make)
    found = analyse(
        [Placement(source, 166_050_000, 12)], 166_000_000, 2.0, detectors=["nfm-voice", "selcall"]
    )
    assert found
    assert not [f.error for o in found for f in o.findings if f.error]
    if mode:
        assert any(evidence(o, mode) for o in found)
    # Selective calls are children of nfm-voice, not speech evidence themselves.
    facts = [
        f.evidence.facts
        for o in found
        for f in o.findings
        if f.evidence and f.evidence.type == "nfm-voice"
    ]
    if access:
        assert facts and all("tone" in f and f["carries"] == "idle" for f in facts)
    else:
        assert not facts


@pytest.mark.parametrize("voice", [False, True])
@pytest.mark.parametrize("snr", [10, 20])
def test_repeated_pulses_on_a_carrier(voice: bool, snr: int) -> None:
    def make(rng: np.random.Generator, seconds: float) -> np.ndarray:
        iq = nfm(rng, seconds, "none") if voice else np.ones(round(seconds * 48_000), np.complex64)
        train = telemetry.pulse_train(np.random.default_rng(5))
        first = iq.size // 3
        iq[first : first + train.size] = train
        return iq

    source = Generator("pulses", 48_000, 10_500, (0, 0), make)
    [observed] = analyse(
        [Placement(source, 460_050_000, snr)],
        460_000_000,
        3,
        rate_hz=200_000,
        detectors=["nfm-voice", "telemetry"],
    )
    assert observed.named.type == ("nfm-voice" if voice else "pulse-12")
    assert observed.named.certainty == Certainty.MEASURED
    assert observed.named.disputed == voice


def test_voice_with_a_short_tone() -> None:
    def make(rng: np.random.Generator, seconds: float) -> np.ndarray:
        iq = nfm(rng, seconds, "none")
        t = np.arange(12_000) / 48_000
        iq[48_000:60_000] = fm(2000 * np.sin(2 * np.pi * 1000 * t), 48_000)
        return iq

    source = Generator("call", 48_000, 9000, (0, 0), make)
    [observed] = analyse(
        [Placement(source, 460_050_000, 15)],
        460_000_000,
        3,
        rate_hz=200_000,
        detectors=["nfm-voice"],
    )
    assert observed.named.type == "nfm-voice"
    assert observed.named.certainty == Certainty.MEASURED
