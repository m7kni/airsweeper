"""Read an aligned, centred GSM sync burst and its following public SI3, offline.

3GPP TS 45.002 (bursts and BCCH schedule), 45.004 (differential GMSK),
45.003 (SCH and BCCH channel coding), 44.018 (synchronisation information
and System Information Type 3) and 24.008 (location area identification).
Only exact codewords count. The wide-channel reader requires both SCH and SI3.
"""

from __future__ import annotations

from itertools import pairwise
from math import gcd
from typing import TypedDict

import numpy as np
from numpy.typing import NDArray
from scipy import signal

from airsweeper.detectors.cellular import BIT_HZ, FRAME_S, SYNC, TONE_HZ, TRAINING, find_tones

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
    arfcn: int


def downlink_arfcn(carrier_hz: float) -> int | None:
    """GSM 900, extended railway GSM and DCS 1800 downlink raster (TS 45.005)."""
    for base, first, last in (
        (918_200_000, 940, 1023),
        (935_000_000, 0, 124),
        (1_805_200_000, 512, 885),
    ):
        step = round((carrier_hz - base) / 200_000)
        if first <= first + step <= last and abs(carrier_hz - base - step * 200_000) < 75_000:
            return first + step
    return None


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


_SAMPLES_HZ = 4 * BIT_HZ
_BCCH_SAMPLES = 20592
_TRAINING_DIFF = np.array([a != b for a, b in pairwise(SYNC)])


def _aligned_si3(iq: _IQ, around: int) -> tuple[int, Broadcast] | None:
    # Tone centres are estimates. Test only alignments whose long training
    # sequence has the right differential signs before attempting codewords.
    begin = max(0, around - 220)
    end = min(iq.size - _BCCH_SAMPLES + 1, around + 221)
    if begin >= end:
        return None
    turns = (iq[2:] * iq[:-2].conj()).imag
    at = np.arange(begin, end)[:, None] + 4 * np.arange(43, 106)
    matches = np.all((turns[at] < 0) == _TRAINING_DIFF, axis=1)
    for start in np.flatnonzero(matches) + begin:
        fields = read_gsm_broadcast(iq[start : start + _BCCH_SAMPLES], public_fields=True)
        if fields and "cell_id" in fields:
            return int(start), fields
    return None


def search_gsm_broadcast(iq: _IQ, rate: int, centre_hz: float) -> tuple[float, Broadcast] | None:
    """Find FCCH, correct its carrier offset, and return only a checked BCCH SI3.

    Call on a contiguous GSM passband, with both sides of the expected carrier.
    Delay is the SCH onset on the supplied sample clock. No traffic slots or
    common-channel messages are parsed.
    """
    samples = iq[: 2 * rate]
    if rate < 240_000 or samples.size < rate // 40 or not np.isfinite(samples).all():
        return None
    if (tones := find_tones(samples, rate)) is None:
        return None
    offset = tones.hz - TONE_HZ
    arfcn = downlink_arfcn(centre_hz + offset)
    if arfcn is None or abs(offset) + 100_000 > rate / 2:
        return None
    # Work on a short burst train at a time, while retaining the exact GSM
    # 4x symbol clock and the phase estimated from the FCCH.
    divisor = gcd(13_000_000, 12 * rate)
    up, down = 13_000_000 // divisor, 12 * rate // divisor
    if max(up, down) > 10_000:
        return None  # arbitrary recording rates use the harvest channel bank first
    for tone in tones.times:
        expected = tone + FRAME_S - 74 / BIT_HZ
        first = max(0, round((expected - 0.0006) * rate))
        stop = min(samples.size, round((expected + _BCCH_SAMPLES / _SAMPLES_HZ + 0.0006) * rate))
        if stop <= first:
            continue
        cut = samples[first:stop] * np.exp(-2j * np.pi * offset / rate * np.arange(stop - first))
        aligned = signal.resample_poly(cut.astype(np.complex64), up, down)
        around = round((expected - first / rate) * _SAMPLES_HZ)
        if result := _aligned_si3(aligned, around):
            start, fields = result
            fields["arfcn"] = arfcn
            return first / rate + start / _SAMPLES_HZ, fields
    return None
