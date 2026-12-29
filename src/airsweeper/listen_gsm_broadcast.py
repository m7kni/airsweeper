"""Read an aligned, centred GSM sync burst and its following public SI3, offline.

3GPP TS 45.002 (bursts and BCCH schedule), 45.004 (differential GMSK),
45.003 (SCH and BCCH channel coding), 44.018 (synchronisation information
and System Information Type 3) and 24.008 (location area identification).
Only exact codewords count. There is no acquisition or error correction.
"""

from __future__ import annotations

from typing import TypedDict

import numpy as np
from numpy.typing import NDArray

from airsweeper.detectors.cellular import SYNC, TRAINING

type _Bits = NDArray[np.uint8]
type _IQ = NDArray[np.complex64]


class Broadcast(TypedDict, total=False):
    """Only the fields justified by checked public broadcasts, preserving leading zeros."""

    frame_number: int
    bsic: int
    mcc: str
    mnc: str
    lac: int
    cell_id: int


def _burst(iq: _IQ, frame: int, training: str) -> _Bits | None:
    start = frame * 1250 * 4
    x = iq[start : start + 148 * 4].astype(np.complex128)
    if x.size != 148 * 4 or not np.isfinite(x).all() or not x.all():
        return None
    # Phase direction in the centre of each symbol says whether the bit
    # changed. The initial tail bit is zero, regardless of preceding phase.
    turns = (x[6::4] * x[4::4].conj()).imag
    if np.any(turns == 0):
        return None
    bits = np.zeros(148, np.uint8)
    bits[1:] = np.bitwise_xor.accumulate((turns < 0).astype(np.uint8))
    edge = (148 - len(training)) // 2
    if (
        bits[:3].any()
        or bits[-3:].any()
        or not np.array_equal(bits[edge:-edge], [int(c) for c in training])
    ):
        return None
    return np.concatenate((bits[3:edge], bits[-edge:-3]))


def _checked(coded: _Bits, length: int, generator: int) -> _Bits | None:
    # XOR of the two convolutional outputs gives the preceding input.
    # Recover it directly, then require both branches and all four tail bits.
    a, b = coded[::2], coded[1::2]
    u = np.zeros(a.size + 4, np.uint8)
    u[4:-1] = a[1:] ^ b[1:]
    if a[0] != b[0] or u[-4:].any() or not np.array_equal(a, u[4:] ^ u[1:-3] ^ u[:-4]):
        return None
    # Divide the information and uncomplemented parity by the full polynomial.
    word = u[4:-4].copy()
    word[length:] ^= 1
    remainder = 0
    for bit in word:
        remainder = (remainder << 1) | int(bit)
        if remainder.bit_length() == generator.bit_length():
            remainder ^= generator
    return word[:length] if remainder == 0 else None


def _si3(iq: _IQ, bsic: int) -> Broadcast:
    rows = np.empty((4, 114), np.uint8)
    for row in range(4):
        data = _burst(iq, row + 1, TRAINING[bsic & 7])
        if data is None or not data[57:59].all():
            return {}
        rows[row] = np.concatenate((data[:57], data[59:]))
    k = np.arange(456)
    coded = rows[k % 4, 2 * ((49 * k) % 57) + (k % 8) // 4]
    info = _checked(coded, 184, (1 << 40) | 0x4820009)
    if info is None:
        return {}
    block = np.packbits(info, bitorder="little").tobytes()
    # L2 pseudo-length 18, RR with zero skip indicator, SI3.
    if block[:3] != b"\x49\x06\x1b":
        return {}
    a, b, c = block[5:8]
    digits = [a & 15, a >> 4, b & 15, c & 15, c >> 4]
    if b >> 4 != 15:
        digits.append(b >> 4)
    lac = int.from_bytes(block[8:10], "big")
    if max(digits) > 9 or lac in (0, 0xFFFE):
        return {}
    plmn = "".join(map(str, digits))
    return {
        "mcc": plmn[:3],
        "mnc": plmn[3:],
        "lac": lac,
        "cell_id": int.from_bytes(block[3:5], "big"),
    }


def read_gsm_broadcast(iq: _IQ, *, public_fields: bool = False) -> Broadcast | None:
    """Keep the original timing-only interface unless public fields are requested."""
    if iq.shape != (20592 if public_fields else 592,):
        return None
    coded = _burst(iq, 0, SYNC)
    if coded is None:
        return None
    info = _checked(coded, 25, 0x575)
    if info is None:
        return None
    # SCH fields span octets sent low bit first, then a single final bit.
    first, second, third, last = map(int, np.packbits(info, bitorder="little"))
    t1 = ((first & 3) << 9) | (second << 1) | (third >> 7)
    t2 = (third >> 2) & 31
    reduced = ((third & 3) << 1) | last
    if t2 >= 26 or reduced > 4:
        return None
    t3 = 10 * reduced + 1
    frame = 1326 * t1 + 51 * ((t3 - t2) % 26) + t3
    result: Broadcast = {"frame_number": frame}
    if public_fields:
        result["bsic"] = first >> 2
        # Only slot zero after SCH and only in the regular SI3 multiframes.
        if t3 == 1 and (frame // 51) % 8 in (2, 6):
            result.update(_si3(iq, first >> 2))
    return result
