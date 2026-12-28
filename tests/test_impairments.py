"""Physical controls and paired sensitivity counts for the synthetic stress profile."""

from pathlib import Path

import numpy as np
import pytest

from airsweeper import bench
from airsweeper.synth import generators
from airsweeper.synth.impairments import Profile, fade, stressed
from airsweeper.synth.scene import Placement


def test_fading_power_and_direct_path() -> None:
    tone = np.ones(48_000, dtype=np.complex64)
    for kind, direct in (("Rayleigh", 0), ("Rician", 2 / np.sqrt(5))):
        samples = np.concatenate([fade(tone, 48_000, kind, seed) for seed in range(64)])
        assert np.mean(np.abs(samples) ** 2) == pytest.approx(1, abs=0.1)
        assert abs(samples.mean() - direct) < 0.1


def test_shift_drift_blocker_and_clipping() -> None:
    centre, rate = 100_000_000, 240_000
    profile = Profile(rate, "Rician", 30, "ci8")
    target = Placement(generators()["carrier"], centre, 35)
    iq = stressed(target, centre, 1, 32, profile)
    assert np.isfinite(iq).all() and np.abs(iq.view(np.float32)).max() == 1
    assert 0 < np.mean(np.abs(iq.view(np.float32)) == 1) < 0.01
    frequencies = np.fft.fftfreq(rate // 5, 1 / rate)
    power = np.abs(np.fft.fft(iq.reshape(5, -1), axis=1)) ** 2
    # A sweep of 180 Hz starts at +350 Hz, not a fixed translation or drift of the blocker.
    wanted = (frequencies > 200) & (frequencies < 650)
    peak = frequencies[wanted][power[:, wanted].argmax(axis=1)]
    assert 330 <= peak[0] <= 410 and 470 <= peak[-1] <= 550
    blocker = (frequencies > 12_000) & (frequencies < 15_000)
    ratio = power[:, blocker].sum() / power[:, wanted].sum()
    assert 27 < 10 * np.log10(ratio) < 33


def test_paired_family_deltas(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def measured(tasks: list[bench.Task], jobs: int) -> list[bench.Result]:
        assert jobs == 1
        negatives = [t for t in tasks if t.kind == "negative"]
        assert {(t.name, t.negative_seconds) for t in negatives} == {("noise", 15), ("strong", 15)}
        signals = [t for t in tasks if t.kind == "type"]
        expected = {
            (name, rate, seed, 15)
            for name in ("ppm-24", "ppm-36")
            for rate in (2_400_000, 8_000_000, 10_000_000)
            for seed in (1, 2)
        }
        for arm in (True, False):
            pairs = [
                (t.name, t.rate_hz, t.seed, t.snr_db)
                for t in signals
                if (t.impairment is None) == arm
            ]
            assert set(pairs) == expected and len(pairs) == len(expected)
        return [
            bench.Result(t, level=2 if not t.impairment or t.name == "ppm-24" else 0) for t in tasks
        ]

    monkeypatch.setattr(bench, "execute", measured)
    report = tmp_path / "deltas"
    assert bench.run("impairments", types=["ppm-24", "ppm-36"], trials=2, out=report) == 0
    text = report.read_text()
    assert text.count("| 4 | 100.0% | 50.0% | -50.0 |") == 3
    assert "cu8" in text and "ci8" in text and "burst_formats" in text
    assert bench.run("impairments", update=True) == 2
    assert bench.run("impairments", background=tmp_path) == 2
    assert bench.run("impairments", types=["missing"]) == 2
