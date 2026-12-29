"""Double-rate invented ADC compared with an ordinary quadrature downconverter."""

from __future__ import annotations

import numpy as np
import pytest

from airsweeper.real_iq import RealForward, pack
from airsweeper.stream_bank import IQ, Bank, Cut
from airsweeper.synth.base import fm

RATE = 10_000_000
CUTS = [Cut(hz, 12_500, 32_000) for hz in (-3_300_000, 0, 2_700_000)]


def adc(seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    count = 1_200_000
    samples = rng.normal(0, 0.08, count).astype(np.float32)
    for cut in CUTS:
        steps = np.full(count, RATE // 2 + cut.offset + 1000, dtype=np.float64)
        samples += 0.02 * fm(steps, RATE * 2).real
    return samples


def quadrature(samples: np.ndarray) -> IQ:
    # Mix the real signal down at Fs/4. The standard bank rejects its image
    # at the other end of the band before reducing the output sample rate.
    mixed = np.empty(len(samples), np.complex64)
    mixed[0::4] = samples[0::4]
    mixed[1::4] = -1j * samples[1::4]
    mixed[2::4] = -samples[2::4]
    mixed[3::4] = 1j * samples[3::4]
    mixed *= 2
    return mixed


def snr(iq: IQ) -> float:
    signal = iq[160:-160] * np.exp(-2j * np.pi * np.arange(len(iq) - 320) / 32)
    return float(10 * np.log10(abs(signal.mean()) ** 2 / signal.var()))


@pytest.mark.parametrize("seed", [9, 14, 35])
def test_packed_snr(seed: int) -> None:
    samples = adc(seed)
    standard = Bank(2 * RATE, CUTS)
    packed = Bank(RATE, CUTS, forward=RealForward(standard.size // 2))
    reference = np.hstack([batch.iq for batch in standard.stream([quadrature(samples)])])
    actual = np.hstack([batch.iq for batch in packed.stream([pack(samples)])])
    assert reference.shape == actual.shape == (3, 1920)
    for row in range(len(CUTS)):
        wanted, got = reference[row, :], actual[row, :]
        assert snr(wanted) > 5
        assert abs(snr(wanted) - snr(got)) < 0.1
        np.testing.assert_allclose(got, wanted, atol=1e-6)


def test_adc_dc_is_not_a_carrier() -> None:
    frame = np.ones(2048, dtype=np.float32)
    np.testing.assert_array_equal(RealForward(1024)(pack(frame)), 0)
    with pytest.raises(ValueError, match="pairs"):
        pack(frame[:-1])
