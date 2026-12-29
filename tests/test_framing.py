"""Line coding and checksum conventions shared by packet detectors."""

import numpy as np

from airsweeper import framing


def test_framing_crc_conventions() -> None:
    # Published check values for CRC-16/IBM-3740, CRC-8/SMBUS,
    # CRC-16/KERMIT and CRC-8/MAXIM-DOW respectively.
    data = b"123456789"
    assert framing.crc16(data, 0x1021, 0xFFFF) == 0x29B1
    assert framing.crc8(data, 0x07, 0) == 0xF4
    assert framing.reflected_crc(data, 0x8408) == 0x2189
    assert framing.reflected_crc(data, 0x8C) == 0xA1


def test_framing_manchester_prefix() -> None:
    chips = np.array([1, 0, 0, 1, 0, 1, 1, 1, 0, 1], dtype=np.uint8)
    # A broken pair ends the run even if valid pairs follow it.
    np.testing.assert_array_equal(framing.manchester(chips, chip=0), [1, 0, 0])
    np.testing.assert_array_equal(framing.manchester(chips, chip=1), [0, 1, 1])
    np.testing.assert_array_equal(framing.manchester(chips[:5], chip=1), [0, 1])


def test_framing_pn9_partial_byte() -> None:
    # First 13 bits of the CCITT sequence, before any per-byte reversal.
    assert np.packbits(framing.pn9_whiten(13)).tobytes() == b"\xff\x80"
