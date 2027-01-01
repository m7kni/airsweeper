"""All signals are generated. Only distinct checked packets can raise certainty."""

from __future__ import annotations

import numpy as np
import pytest
from scipy import signal

from airsweeper import listen_pulses
from airsweeper.channel import Channel
from airsweeper.detectors import burst_formats
from airsweeper.detectors.base import Context
from airsweeper.detectors.burst_formats import BurstFormats
from airsweeper.model import Candidate, Certainty, Span
from airsweeper.synth import generators
from airsweeper.synth.base import IQ
from airsweeper.synth.burst_formats import framed, pairs, ppm
from tests.harness import assert_named, evidence, one


@pytest.mark.parametrize("format_id", BurstFormats.types)
def test_format_certainty(format_id: str) -> None:
    # The complete synthetic recording contains several distinct checked packets.
    expected = Certainty.DECODED if format_id == "fsk-length-30k" else Certainty.MEASURED
    observed = assert_named(format_id, expected, detectors=["burst-formats"])
    found = evidence(observed, format_id)
    assert found and found.certainty == expected
    assert not found.facts and not found.content


@pytest.mark.parametrize("mode", ["ppm-24", "ppm-36"])
def test_noisy_ppm_at_the_low_channel_rate(mode: str) -> None:
    # A 2 MS/s sweep cuts these narrow signals at 25 kS/s. One seed is a matter of luck.
    seeds = range(200, 212)
    runs = [one(mode, 15, seed=n, detectors=["burst-formats"], rate_hz=2_000_000) for n in seeds]
    found = [hit is not None and hit.named.type == mode for hit, _ in runs]
    assert sum(found) >= 9, f"{sum(found)} of {len(found)}"


def measure(iq: IQ, rate: int, width: int) -> list[str]:
    spans = (Span(0, len(iq) / rate),)
    candidate = Candidate(0, -width // 2, width // 2, 0, 20, -30, 1, spans)
    channel = Channel(candidate, rate, iq, spans, 0.0001)
    return [hit.type for hit in BurstFormats().examine(channel, Context(0, rate, channel.seconds))]


@pytest.mark.parametrize("size", [24, 36])
def test_require_three_equal_rows(size: int) -> None:
    rng = np.random.default_rng(42)
    for copies, shuffle in [(2, False), (4, True)]:
        assert not measure(ppm(rng, 1, size=size, copies=copies, shuffle=shuffle), 100000, 10000)


@pytest.mark.parametrize("size", [24, 36])
def test_ppm_sweep_and_listen_agree(size: int) -> None:
    rate = 100_000
    rng = np.random.default_rng(21)
    iq = ppm(rng, 0.5, size=size, copies=3)
    assert measure(iq, rate, 10_000) == [f"ppm-{size}"]
    [(start, check, row)] = listen_pulses.read(iq, rate, "repeated-ppm")
    assert start == pytest.approx(0.04, abs=0.0001)
    assert check is None
    assert row["certainty"] == "measured" and row["timing"] == "measurement"
    assert row["passed"] is None
    assert row["partial_decode"] == {
        "reason": "repeat_only",
        "corrected": 0,
        "fields": ["modulation", "row_bits", "minimum_copies", "offset_hz"],
    }
    assert row["decoded"] == {
        "frame_hex": row["decoded"]["frame_hex"],
        "frame_bits": size,
        "modulation": "OOK",
        "row_bits": size,
        "minimum_copies": 3,
        "offset_hz": 0,
    }
    assert len(bytes.fromhex(row["decoded"]["frame_hex"])) == (size + 7) // 8
    shuffled = ppm(rng, 0.5, size=size, copies=4, shuffle=True)
    assert not measure(shuffled, rate, 10_000)
    assert not list(listen_pulses.read(shuffled, rate, "repeated-ppm"))


def test_require_both_clocks_and_timing() -> None:
    rng = np.random.default_rng(51)
    assert not measure(pairs(rng, 2, delay=0.06), 25000, 10000)
    assert not measure(pairs(rng, 0.55), 25000, 10000)


def test_require_length_and_sync() -> None:
    rng = np.random.default_rng(19)
    assert not measure(framed(rng, 1, sync=0x2DD5), 240000, 75000)
    assert not measure(framed(rng, 1, extra=2), 240000, 75000)


@pytest.mark.parametrize("key", BurstFormats.types)
def test_controls(key: str) -> None:
    rng = np.random.default_rng(123)
    gen = generators()[key]
    rate = int(gen.rate_hz)
    iq = gen.make(rng, 1.5)
    noise = (rng.normal(size=iq.size) + 1j * rng.normal(size=iq.size)).astype(np.complex64)
    assert measure(iq + noise * 0.03, rate, int(gen.width_hz)) == [key]
    assert not measure(rng.permutation(iq), rate, int(gen.width_hz))
    assert not measure(noise, rate, int(gen.width_hz))
    shifted = iq * np.exp(2j * np.pi * 0.48 * np.arange(iq.size))
    cut = signal.fftconvolve(shifted, signal.firwin(151, gen.width_hz * 0.55, fs=rate), mode="same")
    assert not measure((cut + 0.025 * noise).astype(np.complex64), rate, int(gen.width_hz))


@pytest.mark.parametrize("delay,expected", [(0.5, True), (0.4, False), (0.8, False)])
def test_pairs_across_channel_pieces(delay: float, expected: bool) -> None:
    rate = 25000
    wave = pairs(np.random.default_rng(71), 1.3)
    # In the last case concatenation would falsely put the pairs 500 ms apart.
    first = 0.5 if delay == 0.8 else 0.2
    cut = np.concatenate([wave[: round(rate * first)], wave[rate // 2 : rate // 2 + rate // 5]])
    spans = (Span(22, 22 + first), Span(22 + delay, 22.2 + delay))
    candidate = Candidate(0, -5500, 5500, 0, 20, -30, 0.1, spans)
    ch = Channel(candidate, rate, cut, spans, 0.0001)
    found = [e.type for e in BurstFormats().examine(ch, Context(0, rate, 30))]
    assert ("fsk-pairs" in found) == expected


@pytest.mark.parametrize("seed", [20001, 20002, 20004, 20102])
def test_length_burst_with_split_tones(seed: int) -> None:
    observed = assert_named(
        "fsk-length-30k", Certainty.MEASURED, seed=seed, detectors=["burst-formats"]
    )
    assert observed.candidate.width_hz > 50000


@pytest.mark.parametrize("size", [24, 36])
def test_ppm_short_final_pulse_and_silence_break(size: int) -> None:
    rng = np.random.default_rng(77)
    iq = ppm(rng, 1.0, size=size, copies=3)
    active = np.flatnonzero(abs(iq) > 0)
    # Trim the final stop pulse to half its width while keeping earlier pulses intact.
    start = int(np.flatnonzero(np.diff(abs(iq) > 0))[-2]) + 1
    iq[(start + int(active[-1]) + 1) // 2 :] = 0
    assert measure(iq, 100000, 10000) == [f"ppm-{size}"]
    # Two two-copy bursts separated by silence must not bridge across the gap.
    two = ppm(np.random.default_rng(78), 0.4, size=size, copies=2)
    assert not measure(np.concatenate([two, np.zeros(20000, np.complex64), two]), 100000, 10000)


@pytest.mark.parametrize("size", [24, 36])
def test_ppm_narrow_carrier_and_drift(size: int) -> None:
    rng = np.random.default_rng(88)
    rate = 100000
    iq = ppm(rng, 1.0, size=size, copies=3)
    t = np.arange(iq.size) / rate
    # Offset carrier beside a +25 dB adjacent tone 7 kHz away.
    shifted = iq * np.exp(2j * np.pi * (-3000) * t)
    tone = 18.0 * np.exp(2j * np.pi * 4000 * t)
    assert measure((shifted + tone).astype(np.complex64), rate, 50000) == [f"ppm-{size}"]
    # Strongly drifting burst (12 kHz sweep) still passes via the wideband fallback.
    active = np.flatnonzero(abs(iq) > 0)
    span = max(1, int(active[-1] - active[0]))
    f_inst = 12000.0 * np.clip((np.arange(iq.size) - active[0]) / span - 0.5, -0.5, 0.5)
    drifted = (iq * np.exp(2j * np.pi * np.cumsum(f_inst) / rate)).astype(np.complex64)
    assert measure(drifted, rate, 50000) == [f"ppm-{size}"]


def test_ppm_drifting_train_beside_a_steady_one() -> None:
    rate = 100000
    steady = ppm(np.random.default_rng(88), 1.0, size=36, copies=3)
    drift = ppm(np.random.default_rng(89), 1.0, size=24, copies=3)
    active = np.flatnonzero(abs(drift) > 0)
    turn = np.clip((np.arange(drift.size) - active[0]) / (active[-1] - active[0]) - 0.5, -0.5, 0.5)
    drift = drift * np.exp(2j * np.pi * np.cumsum(20000.0 * turn) / rate)
    window = np.concatenate([steady[: rate // 2], drift[: rate // 4]]).astype(np.complex64)
    found = list(burst_formats._ppm_bursts(window, rate, burst_formats._ppm_taps(rate)))
    assert sorted(bits for _, bits, _ in found) == [24, 36]
