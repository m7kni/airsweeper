"""Measurements follow the modulation on each narrow cut, wherever it was tuned."""

import numpy as np
import pytest

from airsweeper.harvest import decode, parse
from airsweeper.synth import telemetry
from airsweeper.synth.sample_clock import clock_line
from airsweeper.synth.scene import mix, resample, write_scene
from tests.test_harvest_associations import CENTRE, HZ, RATE, _add


def _run(folder, iq, channels, rate=RATE):
    meta = write_scene(folder, "timing", iq, CENTRE, rate)
    plan = parse([f"{hz}:{width}:observe" for hz, width in channels])
    work = decode.Work(folder / "timing.sigmf-meta", meta, plan, 0, False, folder, True)
    results, errors, _, _ = decode.scan(work, None)
    assert not errors
    for request in plan:
        output = results[request, 0].output
        assert output
        for kind, item in output:
            assert kind == "observations" and item["mode"] == "unknown" and "passed" not in item
            assert not item.get("symbol_rate")
        yield [item["facts"] for _, item in output]


def test_separate_transition_rates_with_overlapping_bursts(tmp_path):
    rng = np.random.default_rng(24)
    iq = mix([], CENTRE, RATE, 0.35, rng)
    for at in (0.05, 0.11, 0.17, 0.23):
        _add(iq, telemetry.four_level(rng, 0.035), at, HZ + 250)
        fast = resample(telemetry.four_level(rng, 0.037), 50000, 48000)
        _add(iq, fast, at, HZ + 12500 - 170)
    lower, upper, mixed = _run(tmp_path, iq, [(HZ, 12000), (HZ + 12500, 12000), (HZ + 6250, 28000)])
    for group, expected in ((lower, 4800), (upper, 5000)):
        assert len(group) == 4
        for facts in group:
            assert facts["periodicity"]["transition_hz"] == pytest.approx(expected, abs=40)
            assert facts["periodicity"]["interval_ms"] == pytest.approx(60, abs=5)
            assert "protocol" not in facts["periodicity"]
    assert not any(row.get("periodicity") for row in mixed)


@pytest.mark.parametrize("depth, period", [(0.02, 2048), (0.0, 2048), (0.02, 2000)])
def test_a_clock_candidate_needs_the_ripple_and_stays_unchecked(tmp_path, depth, period):
    rate = 512_000
    offset = rate // 10
    iq = mix([], CENTRE, rate, 1.5, np.random.default_rng(25), noise_rms=0.001)
    iq += clock_line(rate, 1.5, offset, depth=depth, period=period)
    [[facts]] = _run(tmp_path, iq, [(CENTRE + offset + 100, 12000)], rate)
    if depth and period == 2048:
        line = facts["clock"]
        assert line["certainty"] == "likely" and line["ripple_hz"] == 250
        assert line["carrier_fraction"] > 0.95
    else:
        assert not facts.get("clock")


def test_a_power_beat_is_not_a_symbol_rate(tmp_path):
    # Two plain carriers 10 kHz apart can produce the same envelope line.
    rng = np.random.default_rng(27)
    iq = mix([], CENTRE, RATE, 0.2, rng, noise_rms=0.001)
    for offset in (-5000, 5000):
        iq[10000:20000] += clock_line(RATE, 0.05, HZ - CENTRE + offset, depth=0)
    [[facts]] = _run(tmp_path, iq, [(HZ, 12500)])
    assert facts["periodicity"]["power_hz"] == pytest.approx(10000, abs=25)
    assert "protocol" not in facts["periodicity"] and not facts.get("clock")
