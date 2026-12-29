"""Exercise the channel cut and the measurement on synthetic signals."""

from __future__ import annotations

import numpy as np
import pytest

from airsweeper.channel import Channel
from airsweeper.detectors.alternation import Alternation, measure_pulse
from airsweeper.detectors.base import Context
from airsweeper.model import Candidate, Certainty, Evidence, Span
from airsweeper.synth.alternation import isolated, pair
from airsweeper.synth.base import IQ, fm
from tests.harness import assert_named, evidence


def read_channel(iq: IQ, *, split: bool = False, rate: int = 512000) -> list[Evidence]:
    spans = (Span(0, 0.003), Span(1, 1.005)) if split else (Span(0, iq.size / rate),)
    candidate = Candidate(0, -60000, 60000, 0, 20, -20, 0.2, spans)
    channel = Channel(candidate, rate, iq, spans, 0.0018)
    return list(Alternation().examine(channel, Context(0, rate, iq.size / rate)))


@pytest.mark.parametrize(("length", "form"), [(130, "short"), (270, "extended")])
@pytest.mark.parametrize("level", [0.5, 1.0])
def test_whole_pulse(length: int, form: str, level: float) -> None:
    for seed in np.random.SeedSequence(816).spawn(8):
        for dip in (slice(0, 0), slice(148, 160)):
            iq = isolated(np.random.default_rng(seed), length, level, dip=dip)
            assert measure_pulse(iq) == length
            (found,) = read_channel(iq, rate=250000)
            assert found.facts["form"] == form
            assert found.certainty == Certainty.MEASURED and not found.content


def opening(extended: bool, errors: tuple[int, ...] = ()) -> IQ:
    tones = np.array([1] * 4 + [-1, 1] * 13 + [-1, -1, 1 if extended else -1])
    tones[list(errors)] *= -1
    hz = np.repeat(tones, 8) * 24000.0 + np.linspace(-9000, 9000, 264)
    return fm(hz, 512000)


@pytest.mark.parametrize("gap", [8, 32, 56])
def test_joined_openings(gap: int) -> None:
    short = opening(False)
    joined = np.r_[short, np.zeros(gap), short]
    iq = np.pad(joined.astype(np.complex64), 512)
    (found,) = read_channel(iq)
    assert found.facts["form"] == "short"
    assert found.facts["spacing"] == pytest.approx((264 + gap) / 512000, abs=0.00001)
    assert found.facts["next_duration"] == pytest.approx(33 / 64000, abs=0.00001)


def test_extended_indicator() -> None:
    rng = np.random.default_rng(734)
    tail = fm(np.repeat(rng.choice([-24000.0, 24000.0], 36), 8), 512000)
    for indicator in (True, False):
        iq = np.pad(np.r_[opening(indicator), tail], 512)
        if not indicator:
            assert not read_channel(iq)
            continue
        (found,) = read_channel(iq)
        assert found.facts["form"] == "extended"
        assert set(found.facts) == {"duration", "form", "alternation", "line"}
        assert found.certainty == Certainty.MEASURED and not found.content
        assert not read_channel(np.pad(np.r_[opening(True), tail[:160]], 512))


def test_incomplete_opening() -> None:
    assert not read_channel(np.pad(opening(False)[: 31 * 8], 512))
    assert not read_channel(np.pad(opening(True), 512))
    assert not read_channel(np.pad(opening(False, (0, 1, 30)), 512))
    assert not read_channel(np.pad(opening(False, (8, 14, 22)), 512))
    assert not read_channel(np.pad(opening(False, (26, 28, 31)), 512))
    for errors in ((), (14,), (8, 22), (0, 30)):
        (found,) = read_channel(np.pad(opening(False, errors), 512))
        assert found.facts["form"] == "short"


def test_independent_clock() -> None:
    # Ten samples per symbol. The next opening starts 33.8 symbols later.
    symbols = np.array([1] * 4 + [-1, 1] * 13 + [-1] * 3)
    deviations = np.repeat(symbols, 10) * 24000.0
    first = fm(deviations + 4000, 640000)
    second = fm(deviations - 4000, 640000)
    iq = np.pad(np.r_[first, np.zeros(8, np.complex64), second], 640)
    (found,) = read_channel(iq, rate=640000)
    assert found.facts["form"] == "short"
    assert found.facts["spacing"] == pytest.approx(33.8 / 64000, abs=0.000005)
    assert found.facts["next_duration"] == pytest.approx(33 / 64000, abs=0.000005)
    # The second opening must also carry a short indicator.
    deviations[-10:] = 24000
    wrong = fm(deviations - 4000, 640000)
    assert not read_channel(
        np.pad(np.r_[first, np.zeros(8, np.complex64), wrong], 640), rate=640000
    )


@pytest.mark.parametrize("jitter", [-2, -1, 1, 2])
@pytest.mark.parametrize(("length", "form"), [(130, "short"), (270, "extended")])
def test_edge_jitter(jitter: int, length: int, form: str) -> None:
    for seed in range(8):
        rng = np.random.default_rng(seed)
        iq = isolated(rng, length, 1.0)
        # Move the half-power crossing without changing the symbol clock.
        if jitter < 0:
            iq[200 + jitter : 200] = 0.85 * iq[200]
        else:
            iq[200 : 200 + jitter] *= 0.4
        (found,) = read_channel(iq, rate=250000)
        assert found.facts["form"] == form
        assert found.facts["duration"] == pytest.approx(length / 250000, abs=0.00001)


@pytest.mark.parametrize("length", [130, 270])
def test_noisy_tail(length: int) -> None:
    for seed in range(12):
        rng = np.random.default_rng(seed)
        iq = isolated(rng, length, 1.0)
        end = 200 + (129 if length == 130 else 270)
        # At 5 dB some noise peaks cross half power well after the burst.
        iq[end : end + 40] += 0.4 * (rng.normal(size=40) + 1j * rng.normal(size=40))
        assert measure_pulse(iq) == length


@pytest.mark.parametrize("length", [130, 270])
def test_noisy_openings(length: int) -> None:
    # Check recall over independent noise draws, not one favourable phase.
    for db, minimum in ((4, 10), (6, 40), (9, 65)):
        hits = 0
        for seed in range(80):
            rng = np.random.default_rng(seed)
            iq = isolated(rng, length, 1.0)
            noise = rng.normal(size=iq.size) + 1j * rng.normal(size=iq.size)
            iq += noise * (10 ** (-db / 20) / np.sqrt(2))
            hits += measure_pulse(iq) == length
        assert hits >= minimum


def test_complete_symbol_required() -> None:
    for length, end in ((130, 329), (270, 470)):
        iq = isolated(np.random.default_rng(42), length, 1.0)
        short = iq.copy()
        short[end - 4 : end] = 0
        assert measure_pulse(short) is None
        iq[end : end + 4] = iq[end - 1]
        assert measure_pulse(iq) is None


@pytest.mark.parametrize("jitter", [-2, -1, 1, 2])
def test_second_clock_jitter(jitter: int) -> None:
    first = isolated(np.random.default_rng(40), 130, 1.0)
    second = isolated(np.random.default_rng(41), 130, 1.0)
    # 132 samples between starts is 33.792 symbols at 250 ksample/s.
    first[332:461] = second[200:329]
    if jitter < 0:
        first[332 + jitter : 332] = 0.85 * second[200]
    else:
        first[332 : 332 + jitter] *= 0.4
    (found,) = read_channel(first, rate=250000)
    assert found.facts["form"] == "short"
    assert found.facts["spacing"] == pytest.approx(132 / 250000, abs=0.000004)
    assert found.facts["next_duration"] == pytest.approx(33 / 64000, abs=0.000005)


def test_template_controls() -> None:
    for seed in np.random.SeedSequence(475).spawn(160):
        noise_seed, pulse_seed, phase_seed = seed.spawn(3)
        rng = np.random.default_rng(noise_seed)
        noise = rng.normal(size=800) + 1j * rng.normal(size=800)
        assert measure_pulse(noise) is None
        iq = isolated(np.random.default_rng(pulse_seed), 270, 0.5)
        phase = np.random.default_rng(phase_seed).uniform(-np.pi, np.pi, iq.size)
        assert measure_pulse(abs(iq) * np.exp(1j * phase)) is None


def test_missing_middle() -> None:
    iq = isolated(np.random.default_rng(787), 270, 1.0, dip=slice(180, 230))
    assert not read_channel(iq, rate=250000)


@pytest.mark.parametrize("extended_first", [False, True])
@pytest.mark.parametrize("level", [0.5, 1.0])
def test_duration_and_spacing(extended_first: bool, level: float) -> None:
    for seed in range(8):
        iq = pair(np.random.default_rng(seed), extended_first=extended_first, level=level)
        (found,) = read_channel(iq)
        assert found.certainty == Certainty.MEASURED and not found.content
        assert found.facts["form"] == ("extended" if extended_first else "short")
        assert found.facts["duration"] == pytest.approx(
            (69 if extended_first else 33) / 64000, abs=0.00001
        )
        assert found.facts["spacing"] == pytest.approx(0.003, abs=0.00001)
        assert found.facts["next_duration"] == pytest.approx(
            (33 if extended_first else 69) / 64000, abs=0.00001
        )
        (single,) = read_channel(iq, split=True)
        assert "spacing" not in single.facts and "next_duration" not in single.facts


def test_interrupted_lead() -> None:
    assert not read_channel(pair(np.random.default_rng(1), interrupted=True))


def test_controls() -> None:
    rng = np.random.default_rng(2)
    assert not read_channel(np.empty(0, np.complex64))
    assert not read_channel(np.ones(4096, np.complex64))
    assert not read_channel(pair(rng, rate=30000))
    assert not read_channel(abs(pair(rng)).astype(np.complex64))


def test_independent_controls() -> None:
    noise_hits = phase_hits = 0
    for seed in np.random.SeedSequence(42).spawn(160):
        noise_seed, pulse_seed, phase_seed = seed.spawn(3)
        rng = np.random.default_rng(noise_seed)
        noise = rng.normal(size=4096) + 1j * rng.normal(size=4096)
        noise_hits += bool(read_channel((0.03 * noise).astype(np.complex64)))
        envelope = abs(pair(np.random.default_rng(pulse_seed)))
        phase = np.random.default_rng(phase_seed).uniform(-np.pi, np.pi, envelope.size)
        phase_hits += bool(read_channel((envelope * np.exp(1j * phase)).astype(np.complex64)))
    assert (noise_hits, phase_hits) == (0, 0)


def test_pulse() -> None:
    result = assert_named("alternating-pulse", Certainty.MEASURED, detectors=["alternation"])
    found = evidence(result, "alternating-pulse")
    assert found and found.certainty == Certainty.MEASURED
    assert found.facts["alternation"] == 32000


def measure(burst: IQ, split: bool = False) -> list[Evidence]:
    rng = np.random.default_rng(73)
    iq = (0.03 * (rng.normal(size=2500) + 1j * rng.normal(size=2500))).astype(np.complex64)
    iq[850 : 850 + burst.size] += burst
    spans = (Span(0, 0.002), Span(1, 1.003)) if split else (Span(0, 0.005),)
    candidate = Candidate(0, -60000, 60000, 0, 20, -20, 0.2, spans)
    channel = Channel(candidate, 500000, iq, spans, 0.0018)
    return list(Alternation().examine(channel, Context(0, 500000, 0.005)))


@pytest.mark.parametrize("symbols", [33, 69])
def test_one_moment(symbols: int) -> None:
    # Keep a sinusoidal line independent of the FSK generator, but only in
    # the alternating part. A pure sine lacks the required opening and flag.
    length = round(symbols * 500000 / 64000)
    t = np.arange(length) / 500000
    pure = 34000 * np.sin(2 * np.pi * 32000 * t)
    assert not measure(fm(pure, 500000))
    index = (t * 64000).astype(int)
    tones = np.array([1] * 4 + [-1, 1] * 13 + [-1, -1, 1 if symbols == 69 else -1])
    if symbols == 69:
        tones = np.r_[tones, np.random.default_rng(81).choice([-1, 1], 36)]
    hz = np.where((index >= 4) & (index < 30), -pure, 24000 * tones[index])
    pulse = fm(hz, 500000)
    (found,) = measure(pulse)
    assert found.certainty == Certainty.MEASURED
    assert found.facts["duration"] == pytest.approx(length / 500000, abs=0.00003)
    assert found.facts["line"] == pytest.approx(17000, abs=500)
    assert not measure(pulse, split=True)
    assert not measure(fm(34000 * np.sin(2 * np.pi * 24000 * t), 500000))
    assert not measure(np.random.default_rng(2).permutation(pulse))
    assert not measure(np.tile(pulse, 3))
    assert not measure(np.zeros_like(pulse))


@pytest.mark.parametrize("interrupted", [False, True])
def test_recheck_narrow_burst_on_the_full_pulse_band(interrupted: bool) -> None:
    from dataclasses import replace
    from unittest.mock import Mock

    from airsweeper.detectors.alternation import NarrowAlternation
    from airsweeper.detectors.base import SliceSubject

    wave = pair(np.random.default_rng(65), interrupted=interrupted)
    spans = (Span(0.001, 0.003), Span(0.1, 0.102))
    core = Candidate(1, -4000, 4000, 0, 15, -10, 0.004, spans, origin="burst")
    side = replace(core, id=2, centre_hz=2000, low_hz=-2000, high_hz=6000, snr_db=10)
    detector = NarrowAlternation()
    assert detector.wants(core)
    reader = Mock()
    reader.read.side_effect = lambda start, count: wave[:count].copy()
    subject = SliceSubject(Mock(rate_hz=512000, centre_hz=0), (side, core), reader)
    hits = list(detector.examine(subject, Context(0, 512000, 1)))
    assert [(h.type, h.candidate) for h in hits] == (
        [] if interrupted else [("alternating-pulse", core)]
    )
