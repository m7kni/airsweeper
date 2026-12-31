"""Check clear Aero signalling output from an external offline SatDump front end.

The file-only Aero front end's 1200 bit/s mode writes aligned 12-octet signal
units. This module does not demodulate IQ, interpret a unit's application bytes
or run SatDump. The external process and its output stay with the caller.
"""

from __future__ import annotations

from typing import BinaryIO

_UNIT = 12
_RATE = 1_200


def _crc(data: bytes) -> int:
    value = 0xFFFF
    for octet in data:
        value ^= octet
        for _ in range(8):
            value = (value >> 1) ^ (0x8408 if value & 1 else 0)
    return value ^ 0xFFFF


def count_signal_units(frames: BinaryIO, *, bit_rate: int) -> int:
    """Count CRC-16 passes on complete units, never returning the unit bytes.

    Pass the aligned file from the offline front end for a channel already
    selected as 1200 bit/s Aero. This is not a waveform recogniser or evidence
    that a channel has that bit rate.
    """
    if bit_rate != _RATE:
        raise ValueError("only 1200 bit/s Aero signal units are supported")
    count = 0
    while len(unit := frames.read(_UNIT)) == _UNIT:
        count += _crc(unit[:10]) == int.from_bytes(unit[10:], "little")
    return count
