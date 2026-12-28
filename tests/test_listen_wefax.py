"""Drive the private raster reader with invented USB weather fax captures."""

import numpy as np
import pytest

from airsweeper.listen_wefax import read
from airsweeper.synth.wefax import capture, geometry


@pytest.mark.parametrize(("ioc", "width"), [(576, 1809), (288, 904)])
def test_reads_greyscale_picture_between_phasing_and_stop(ioc, width):
    expected = geometry(ioc)
    # An arbitrary capture offset, a receiver clock mismatch and a dial error.
    tx_rate = 12012
    iq = np.pad(capture(expected, tx_rate), (1733, 0))
    iq *= np.exp(2j * np.pi * 110 / 12000 * np.arange(len(iq))).astype(np.complex64)

    result = read(iq, 12000, ioc=ioc)

    assert result is not None
    assert result.complete
    assert result.start_s == pytest.approx((35 * tx_rate + 1733) / 12000, abs=0.001)
    assert result.duration_s == pytest.approx(7 * tx_rate / 12000, abs=0.001)
    assert result.pixels.shape == (14, width)
    assert result.pixels.dtype == np.uint8
    error = np.abs(result.pixels.astype(int) - expected)
    assert error.mean() < 2
    assert np.quantile(error, 0.99) <= 4
    # A fractional-sample line boundary can mix the first or last pixel
    # with the adjacent row. The flat interiors must retain their full range.
    np.testing.assert_array_equal(result.pixels[6, 1:-1], 255)
    np.testing.assert_array_equal(result.pixels[-1, 1:-1], 0)


def test_keeps_whole_rows_when_the_recording_ends_mid_line():
    expected = geometry()
    rate = 12000
    iq = capture(expected, rate)
    # Drop the APT start and stop, and leave a quarter of the tenth scan line.
    iq = iq[8 * rate + 100 : 35 * rate + 9 * (rate // 2) + rate // 8]

    result = read(iq, rate)

    assert result is not None
    assert not result.complete
    assert result.pixels.shape == (9, 1809)
    assert np.abs(result.pixels.astype(int) - expected[:9]).mean() < 2


def test_needs_phasing_and_pixels():
    expected = geometry()
    rate = 12000
    assert read(capture(expected, rate)[35 * rate :], rate) is None
    assert read(capture(expected[:0], rate), rate) is None
