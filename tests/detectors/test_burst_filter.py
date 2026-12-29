"""A PPM passband can be reused, but its Nyquist clipping belongs to each shift."""

from unittest.mock import patch

import numpy as np
import pytest
from scipy import fft

from airsweeper.detectors.burst_formats import _ppm_slice
from airsweeper.synth.burst_formats import ppm


def test_reuse_passband_across_carriers() -> None:
    iq = ppm(np.random.default_rng(51), 0.35, size=24)
    spectrum = fft.fft(iq)
    with patch.object(np, "cos", wraps=np.cos) as cosine:
        for shift in (0, -9000, 9000):
            moved = np.roll(spectrum, round(shift * iq.size / 100000))
            output, _, _ = _ppm_slice(moved, iq.size, 100000, shift, 5000, 1)
            if not shift:
                reference = output
                assert np.any(reference)
            else:
                np.testing.assert_array_equal(output, reference)
        assert cosine.call_count <= 1, "redesigned the same transition for each carrier"


@pytest.mark.parametrize("sign", [-1, 1])
def test_passband_clipping_is_shift_local(sign: int) -> None:
    # The bin exactly at Nyquist survives, but the next one must not alias.
    spectrum = np.zeros(1000, dtype=np.complex64)
    spectrum[500] = 1
    spectrum[500 + sign] = 10
    output, _, _ = _ppm_slice(spectrum, 1000, 20000, sign * 8000, 5000, 1)
    expected = np.zeros_like(spectrum)
    expected[sign * 100] = 1
    np.testing.assert_array_equal(output, fft.ifft(expected))
    # Move both bins back inside the passband at the same relative offsets.
    centred = np.roll(spectrum, -sign * 400)
    output, _, _ = _ppm_slice(centred, 1000, 20000, 0, 5000, 1)
    np.testing.assert_array_equal(output, fft.ifft(centred))
