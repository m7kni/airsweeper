"""Invented ARINC 618 blocks, including independently damaged parity and BCS."""

import numpy as np

from airsweeper.synth.aviation import (
    ACARS_DEPTH,
    ACARS_RATE,
    AIRCRAFT,
    FLIGHT,
    _lsb_first,
    _odd_parity,
    _reflected_crc,
)
from airsweeper.synth.base import IQ


def position(minutes: int = 30) -> str:
    """Make a POS report from fractions of a degree at the synthetic origin."""
    degrees = 0
    return f"#M1BPOSS{degrees:02}{minutes:02}.0W{degrees:03}{minutes // 2:02}.0,TEST"


def burst(
    text: str | None,
    *,
    address: str = AIRCRAFT,
    label: str = "H1",
    bid: str = "1",
    ack: str = "\x15",
    more: bool = False,
    bad_parity: bool = False,
    bad_crc: bool = False,
) -> IQ:
    """One AM burst at 48 kS/s. None omits STX and the whole text field."""
    body = f"2{address}{ack}{label}{bid}"
    if text is not None:
        prefix = f"M01A{FLIGHT}" if bid.isdigit() else ""
        body += "\x02" + prefix + text
    block = _odd_parity(body.encode("ascii") + (b"\x17" if more else b"\x03"))
    if bad_parity:
        block = bytes([block[0] ^ 128]) + block[1:]
    crc = _reflected_crc(block, 0, invert=False)
    if bad_crc:
        crc = bytes([crc[0] ^ 1]) + crc[1:]
    start = b"\xff" * 16 + _odd_parity(b"+*\x16\x16\x01")
    bits = _lsb_first(start + block + crc + b"\x7f")
    tones = np.where(np.diff(bits, prepend=bits[0]) == 0, 2400, 1200)
    phase = np.cumsum(np.repeat(tones, ACARS_RATE // 2400)) * (2 * np.pi / ACARS_RATE)
    return np.pad((1 + ACARS_DEPTH * np.sin(phase)).astype(np.complex64), 2400)
