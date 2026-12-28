"""Invented UAT state vectors and uplink frames, ICAO Doc 9861 and RTCA DO-358."""

import numpy as np

from airsweeper.synth.aviation import UAT_AIR, UAT_BAUD, UAT_GROUND, UAT_SPS, rs_parity
from airsweeper.synth.base import IQ, bits_of, gfsk

RATE = round(UAT_BAUD * UAT_SPS)


def _burst(sync: int, word: bytes) -> IQ:
    payload = np.unpackbits(np.frombuffer(word, np.uint8))
    bits = np.concatenate((bits_of(sync, 36), payload))
    return gfsk(np.pad(bits, (16, 48)), UAT_SPS, RATE, 312_500, 1.0)


def aircraft(*, kind=0, qualifier=0, fix=True, errors=0) -> IQ:
    """Transmit an invented state vector with optional damaged octets."""
    frame = bytearray(34 if kind else 18)
    frame[0] = kind << 3 | qualifier
    frame[1:4] = bytes([1, 2, 3])
    if fix:
        frame[4:10] = bytes([0xE0, 0, 1, 0x80, 0, 1])
        frame[10:12] = bytes([5, 0x19])
    frame.extend(rs_parity(bytes(frame), 14 if kind else 12))
    for i in range(errors):
        frame[4 + i] ^= 0x55
    return _burst(UAT_AIR, bytes(frame))


def ground(*, valid=True, overrun=False, errors=0) -> IQ:
    """Interleave six uplink blocks. Damage only the final block if requested."""
    frame = bytearray(432)
    frame[6] = (0x20 if valid else 0) | 7
    # A non-FIS-B frame, followed by a product 413 APDU with an invented body.
    frame[8:12] = bytes([1, 1, 0, 0])
    frame[12:20] = bytes([3, 0, 6, 0x74, 0, 0, 0, 0])
    if overrun:
        frame[20] = 0xFF
    rows = []
    for i in range(0, 432, 72):
        block = bytes(frame[i : i + 72])
        rows.append(block + rs_parity(block, 20))
    mixed = bytearray(row[i] for i in range(92) for row in rows)
    for i in range(errors):
        mixed[6 * i + 5] ^= 0xAA
    return _burst(UAT_GROUND, bytes(mixed))
