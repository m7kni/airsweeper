"""Invented carriers through the streaming bank and the current harvest bank."""

import numpy as np
import pytest

from airsweeper.harvest.stream import Tuning, windows
from airsweeper.sigmf import Meta
from airsweeper.stream_bank import Bank, Cut
from airsweeper.synth.base import fm


def test_continuous_tune_matches_harvest(tmp_path):
    rate = 500_000
    iq = fm(np.full(107_250, -49_000.0), rate)
    meta = Meta("sample", "cf32_le", rate, 100_000_000, iq.size, "", "sample")
    tune = Tuning(meta.centre_hz - 50_000, 15_000)
    [(_, _, old, stop)] = windows(tmp_path, meta, {tune}, blocks=iter([iq]))
    bank = Bank(rate, [Cut(-50_000, 15_000, 50_000)])
    parts = list(bank.stream([iq]))
    assert parts[-1].stop_input == stop == iq.size
    got = np.concatenate([p.iq[0] for p in parts])
    # Same tone, amplitude, phase and duration. Exclude filter settling at the
    # recording ends where the two FFT grids sample the shoulder differently.
    assert got.size == old.iq.size == 10_725
    np.testing.assert_allclose(got[100:-100], old.iq[100:-100], atol=1e-4)
    assert bank.noise_widths[0] == pytest.approx(old.noise_power / old.noise_density, rel=0.001)


def test_fractional_bin_and_native_rates_across_read_boundaries():
    rate = 10_000_000
    iq = fm(np.full(375_143, 123_456.0), rate)
    cuts = [Cut(122_456, 15_000, 48_000), Cut(123_456, 30_000, 96_000)]
    bank = Bank(rate, cuts)
    pieces = list(bank.stream(np.split(iq, [1, 11, 11, 139_999, 140_000, 370_000])))
    for i, output in enumerate((48_000, 96_000)):
        rows = [p for p in pieces if p.rows == (i,)]
        got = np.concatenate([p.iq[0] for p in rows])
        assert got.size == round(iq.size * output / rate)
        assert [p.first for p in rows] == [0, *np.cumsum([p.iq.shape[1] for p in rows[:-1]])]
        phase = 123_456 / rate + np.arange(got.size) * (1000 if i == 0 else 0) / output
        expected = np.exp(2j * np.pi * phase)
        np.testing.assert_allclose(got[100:-100], expected[100:-100], atol=1e-4)


@pytest.mark.parametrize("length", [0, 1, 1199, 1200, 1201, 1399, 1400, 1401, 2600])
def test_flush_and_restart_do_not_bridge_a_gap(length):
    bank = Bank(100_000, [Cut(11_001, 15_000, 48_000)])
    iq = fm(np.full(length, 11_001.0), 100_000)
    first = list(bank.stream([iq]))
    assert sum(p.iq.size for p in first) == round(length * 48 / 100)
    assert all(not p.iq.any() for p in bank.stream([np.zeros_like(iq)]))
    for before, after in zip(first, bank.stream([iq]), strict=True):
        np.testing.assert_array_equal(before.iq, after.iq)


def test_flat_response_cannot_wrap_a_carrier_from_the_other_band_edge():
    def flat(cut, rate, size):
        return np.ones(size * cut.rate // rate, np.float32)

    bank = Bank(100_000, [Cut(45_000, 10_000, 48_000)], response=flat)
    wanted = fm(np.full(3000, 45_000.0), 100_000)
    other = fm(np.full(3000, -48_000.0), 100_000)
    middle = list(bank.stream([wanted + other]))[1]
    np.testing.assert_allclose(middle.iq[0], wanted[0], atol=1e-5)


def test_small_budget_splits_rows_without_losing_or_reordering_samples():
    cuts = [Cut(offset, 12_000, 48_000) for offset in (20_000, -20_000, 20_000, 0)]
    iq = fm(np.full(1800, 20_000.0), 100_000)
    reference = list(Bank(100_000, cuts).stream([iq]))
    limited = list(Bank(100_000, cuts, budget=130_000, workers=2).stream([iq]))
    assert len(limited) > len(reference)
    for whole in reference:
        parts = [p for p in limited if p.first == whole.first]
        assert [i for p in parts for i in p.rows] == list(range(4))
        np.testing.assert_allclose(np.vstack([p.iq for p in parts]), whole.iq, atol=1e-6)
    with pytest.raises(ValueError, match="budget"):
        Bank(100_000, cuts, budget=1000)
