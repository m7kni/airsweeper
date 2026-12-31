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


def test_terminal_crc_covers_only_the_body() -> None:
    # CRC-16/IBM-3740, transmitted least significant octet first.
    frame = b"123456789\xb1\x29"
    assert framing.crc_check(frame, 0x1021, 0xFFFF, order="little")
    assert not framing.crc_check(frame, 0x1021, 0xFFFF)
    assert not framing.crc_check(frame[1:], 0x1021, 0xFFFF, order="little")
    assert not framing.crc_check(b"\x00", 0x1021, 0)


def test_burst_gate_keeps_a_gap_at_the_limit() -> None:
    active = np.array([True, False, True, False, False, True])
    assert list(framing.burst_gate(active, 2)) == [(0, 3), (5, 6)]
    assert list(framing.burst_gate(np.zeros(3, dtype=bool), 2)) == []


def test_ook_slice_bridges_short_dropouts_and_rejects_weak_peaks() -> None:
    levels = np.r_[np.ones(5), 0, np.ones(5), 0, 0, 0.55 * np.ones(5), 0, 0, np.ones(5)]
    np.testing.assert_array_equal(framing.ook_slice(levels, 0, 1), [[0, 11], [20, 25]])


def test_framing_manchester_prefix() -> None:
    chips = np.array([1, 0, 0, 1, 0, 1, 1, 1, 0, 1], dtype=np.uint8)
    # A broken pair ends the run even if valid pairs follow it.
    np.testing.assert_array_equal(framing.manchester(chips, chip=0), [1, 0, 0])
    np.testing.assert_array_equal(framing.manchester(chips, chip=1), [0, 1, 1])
    np.testing.assert_array_equal(framing.manchester(chips[:5], chip=1), [0, 1])


def test_framing_pn9_partial_byte() -> None:
    # First 13 bits of the CCITT sequence, before any per-byte reversal.
    assert np.packbits(framing.pn9_whiten(13)).tobytes() == b"\xff\x80"
