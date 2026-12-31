"""Invented output units for the external file-only 1200 bit/s Aero front end."""

from io import BytesIO

import numpy as np
import pytest

from airsweeper.listen_aero import count_signal_units

# The check bytes were computed independently using CRC-HQX with reflected input and output.
FIRST = b"0123456789\x16\x3c"
SECOND = b"abcdefghij\x55\xd0"


def test_counts_only_complete_checked_units_from_a_file(tmp_path):
    frames = tmp_path / "invented.frm"
    damaged = b"!" + FIRST[1:]
    frames.write_bytes(FIRST + damaged + SECOND + SECOND[:-1])
    with frames.open("rb") as stream:
        assert count_signal_units(stream, bit_rate=1_200) == 2


def test_bad_alignment_is_not_a_scan_for_embedded_units():
    assert count_signal_units(BytesIO(b"!" + FIRST + SECOND), bit_rate=1_200) == 0


def test_invented_noise_is_not_checked_signalling():
    for seed in range(16):
        noise = np.random.default_rng(seed).bytes(12 * 24)
        assert count_signal_units(BytesIO(noise), bit_rate=1_200) == 0


def test_other_rates_are_not_supported():
    with pytest.raises(ValueError, match="only 1200 bit/s"):
        count_signal_units(BytesIO(FIRST), bit_rate=600)
