"""Read an aligned, centred GSM sync burst and its public System Information, offline.

3GPP TS 45.002 (bursts and BCCH schedule), 45.004 (differential GMSK),
45.003 (SCH and BCCH channel coding), 44.018 (synchronisation information
and System Information Type 1, 2, 3 and 4) and 24.008 (location area
identification). Soft Viterbi decoding is used for the convolutional code;
the SCH parity and BCCH Fire code are still required. The wide-channel
reader needs only a checked SCH to keep a hit and adds any checked SI blocks.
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


VERSION = 2


class Broadcast(TypedDict, total=False):
    """Only the fields justified by checked public broadcasts, preserving leading zeros."""

    frame_number: int
    bsic: int
    mcc: str
    mnc: str
    lac: int
    cell_id: int
    arfcn: int
    control_channel: dict[str, int | bool]
    cell_options: dict[str, int | bool]
    cell_selection: dict[str, int | bool]
    rach_control: dict[str, int | bool]
    cell_channel_arfcn: list[int]
    neighbour_arfcn: list[int]
    ncc_permitted: int
    frame_hex: str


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


def _viterbi(llr: NDArray[np.float64], steps: int) -> _Bits:
    """Soft Viterbi for the rate 1/2, K=5 GSM convolutional code, terminated at zero."""
    states = np.arange(16)
    u1 = states & 1
    u3 = (states >> 2) & 1
    u4 = (states >> 3) & 1
    a0 = u3 ^ u4
    b0 = u1 ^ u3 ^ u4
    a1 = a0 ^ 1
    b1 = b0 ^ 1
    scores = np.full(16, -1e30)
    scores[0] = 0.0
    back = np.zeros((steps, 16), np.uint8)
    pairs = np.arange(8)
    for t in range(steps):
        sa, sb = float(llr[2 * t]), float(llr[2 * t + 1])
        m0 = np.where(a0, sa, -sa) + np.where(b0, sb, -sb)
        m1 = np.where(a1, sa, -sa) + np.where(b1, sb, -sb)
        previous = scores.copy()
        for x, metric in ((0, m0), (1, m1)):
            n = 2 * pairs + x
            first = previous[pairs] + metric[pairs]
            second = previous[pairs + 8] + metric[pairs + 8]
            choose = second > first
            scores[n] = np.where(choose, second, first)
            back[t, n] = choose.astype(np.uint8)
    bits = np.empty(steps, np.uint8)
    state = 0
    for t in reversed(range(steps)):
        bits[t] = state & 1
        previous = state >> 1
        if back[t, state]:
            previous += 8
        state = previous
    return bits


def _valid_word(bits: _Bits, length: int, generator: int) -> bool:
    """Check the complemented parity and polynomial division used by GSM BCCH/SCH."""
    word = bits.copy()
    word[length:] ^= 1
    remainder = 0
    for bit in word:
        remainder = (remainder << 1) | int(bit)
        if remainder.bit_length() == generator.bit_length():
            remainder ^= generator
    return remainder == 0


def _burst_soft(
    iq: _IQ, frame: int, training: str, segments: tuple[tuple[int, int], ...]
) -> tuple[_Bits, NDArray[np.float64]] | None:
    """Demodulate one burst and return hard bits plus soft confidence per symbol position."""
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
    magnitude = np.abs(turns)
    llr = np.zeros(148, np.float64)
    for first, stop in segments:
        confidence = np.inf
        for position in range(first, stop):
            confidence = min(confidence, float(magnitude[position - 1]))
            llr[position] = confidence if bits[position] else -confidence
    return bits, llr


def _sch(iq: _IQ) -> tuple[int, int, bytes] | None:
    result = _burst_soft(iq, 0, SYNC, ((3, 42), (106, 145)))
    if result is None:
        return None
    _, llr = result
    coded = np.concatenate((llr[3:42], llr[106:145]))
    decoded = _viterbi(coded, 39)
    if decoded[35:].any():
        return None
    info, parity = decoded[:25], decoded[25:35]
    if not _valid_word(np.concatenate((info, parity)), 25, 0x575):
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
    sch = np.packbits(np.concatenate((info, parity)), bitorder="little").tobytes()
    return frame, first >> 2, sch


def _si_block(iq: _IQ, bsic: int, frame: int) -> bytes | None:
    training = TRAINING[bsic & 7]
    rows = np.empty((4, 114), np.float64)
    for row in range(4):
        result = _burst_soft(iq, row + 1, training, ((3, 60), (88, 145)))
        if result is None:
            return None
        bits, llr = result
        if not (bits[60] and bits[87]):
            return None
        rows[row] = np.concatenate((llr[3:60], llr[88:145]))
    coded = np.empty(456, np.float64)
    for k in range(456):
        m = 2 * ((49 * k) % 57) + (k % 8) // 4
        coded[k] = rows[k % 4, m]
    decoded = _viterbi(coded, 228)
    if decoded[224:].any():
        return None
    info, parity = decoded[:184], decoded[184:224]
    if not _valid_word(np.concatenate((info, parity)), 184, (1 << 40) | 0x4820009):
        return None
    return np.packbits(info, bitorder="little").tobytes()


def _lai(data: bytes) -> tuple[str, str, int] | None:
    if len(data) < 5:
        return None
    a, b, c = data[:3]
    digits = [a & 15, a >> 4, b & 15, c & 15, c >> 4]
    if b >> 4 != 15:
        digits.append(b >> 4)
    lac = int.from_bytes(data[3:5], "big")
    if max(digits) > 9 or lac in (0, 0xFFFE):
        return None
    plmn = "".join(map(str, digits))
    return plmn[:3], plmn[3:], lac


def _rach(data: bytes) -> dict[str, int | bool]:
    first, second, third = data[:3]
    return {
        "max_trans": first >> 6 & 3,
        "tx_integer": first >> 2 & 15,
        "cell_bar": bool(first & 2),
        "re": bool(first & 1),
        "acc_barred": third | second << 8,
    }


def _frequency_list(data: bytes) -> list[int] | None:
    """Bit map 0 format of the Cell Channel Description (TS 44.018 10.5.2.1b)."""
    if len(data) < 16 or data[0] & 0xC0:
        return None
    return [i for i in range(1, 125) if data[15 - ((i - 1) >> 3)] & (1 << ((i - 1) & 7))]


def _parse_si(block: bytes, frame: int) -> Broadcast:
    if len(block) < 3 or block[1] != 0x06:
        return {}
    kind = block[2]
    tc = (frame // 51) % 8
    expected = {
        0: {0x19},
        1: {0x1A},
        2: {0x1B},
        3: {0x1C},
        4: {0x03},
        5: {0x02, 0x03},
        6: {0x1B},
        7: {0x1C},
    }
    if kind not in expected[tc]:
        return {}
    if kind == 0x1B:  # SI3
        if len(block) < 19:
            return {}
        lai = _lai(block[5:10])
        if lai is None:
            return {}
        mcc, mnc, lac = lai
        c1, c2, c3 = block[10:13]
        options = block[13]
        s1, s2 = block[14:16]
        return {
            "mcc": mcc,
            "mnc": mnc,
            "lac": lac,
            "cell_id": int.from_bytes(block[3:5], "big"),
            "control_channel": {
                "mscr": bool(c1 & 0x80),
                "att": bool(c1 & 0x40),
                "bs_ag_blks_res": c1 >> 3 & 7,
                "ccch_conf": c1 & 7,
                "cbq3": c2 >> 5 & 3,
                "bs_pa_mfrms": c2 & 7,
                "t3212": c3,
            },
            "cell_options": {
                "dn_ind": bool(options & 0x80),
                "pwrc": bool(options & 0x40),
                "dtx": options >> 4 & 3,
                "radio_link_timeout": options & 15,
            },
            "cell_selection": {
                "cell_resel_hyst": s1 >> 5 & 7,
                "ms_txpwr_max_ccch": s1 & 31,
                "acs": bool(s2 & 0x80),
                "neci": bool(s2 & 0x40),
                "rxlev_acc_min": s2 & 0x3F,
            },
            "rach_control": _rach(block[16:19]),
        }
    if kind == 0x1C:  # SI4
        if len(block) < 13:
            return {}
        lai = _lai(block[3:8])
        if lai is None:
            return {}
        mcc, mnc, lac = lai
        s1, s2 = block[8:10]
        return {
            "mcc": mcc,
            "mnc": mnc,
            "lac": lac,
            "cell_selection": {
                "cell_resel_hyst": s1 >> 5 & 7,
                "ms_txpwr_max_ccch": s1 & 31,
                "acs": bool(s2 & 0x80),
                "neci": bool(s2 & 0x40),
                "rxlev_acc_min": s2 & 0x3F,
            },
            "rach_control": _rach(block[10:13]),
        }
    if kind == 0x19:  # SI1
        if len(block) < 22:
            return {}
        result: Broadcast = {"rach_control": _rach(block[19:22])}
        if (arfcn := _frequency_list(block[3:19])) is not None:
            result["cell_channel_arfcn"] = arfcn
        return result
    if kind in (0x1A, 0x02):  # SI2 and SI2bis
        if len(block) < 22:
            return {}
        result: Broadcast = {"rach_control": _rach(block[19:22])}
        if (arfcn := _frequency_list(block[3:19])) is not None:
            result["neighbour_arfcn"] = arfcn
        if kind == 0x1A and len(block) >= 23:
            result["ncc_permitted"] = block[19]
            result["rach_control"] = _rach(block[20:23])
        return result
    if kind == 0x03:  # SI2ter
        if len(block) < 19:
            return {}
        result: Broadcast = {}
        if (arfcn := _frequency_list(block[3:19])) is not None:
            result["neighbour_arfcn"] = arfcn
        return result
    return {}


def read_gsm_broadcast(iq: _IQ, *, public_fields: bool = True) -> Broadcast | None:
    """Decode SCH and the following BCCH block. Keep SCH fields when SI checks fail."""
    if iq.shape not in ((592,), (20592,)):
        return None
    checked = _sch(iq)
    if checked is None:
        return None
    frame, bsic, sch = checked
    result: Broadcast = {"frame_number": frame, "frame_hex": sch.hex()}
    if not public_fields:
        return result
    result["bsic"] = bsic
    if iq.shape == (20592,) and (block := _si_block(iq, bsic, frame)) is not None:
        result["frame_hex"] = block.hex()
        result.update(_parse_si(block, frame))
    return result


_SAMPLES_HZ = 4 * BIT_HZ
_BCCH_SAMPLES = 20592
_TRAINING_DIFF = np.array([a != b for a, b in pairwise(SYNC)])
SEARCH_SECONDS = 4.0


def _aligned_block(iq: _IQ, around: int) -> tuple[int, Broadcast] | None:
    # Tone centres are estimates. Rank alignments by agreement with the long
    # training sequence before attempting any codeword.
    begin = max(0, around - 220)
    end = min(iq.size - _BCCH_SAMPLES + 1, around + 221)
    if begin >= end:
        return None
    turns = (iq[2:] * iq[:-2].conj()).imag
    at = np.arange(begin, end)[:, None] + 4 * np.arange(43, 106)
    agreement = np.mean((turns[at] < 0) == _TRAINING_DIFF, axis=1)
    for index in np.argsort(-agreement)[:4]:
        if agreement[index] < 0.7:
            break
        start = begin + int(index)
        fields = read_gsm_broadcast(iq[start : start + _BCCH_SAMPLES])
        if fields and "bsic" in fields:
            return int(start), fields
    return None


def search_gsm_broadcast(iq: _IQ, rate: int, centre_hz: float) -> tuple[float, Broadcast] | None:
    """Find FCCH, correct its carrier offset, and return checked SCH/SI fields.

    Call on a contiguous GSM passband, with both sides of the expected carrier.
    Delay is the SCH onset on the supplied sample clock. No traffic slots or
    common-channel messages are parsed. A checked SCH is retained without SI.
    """
    samples = iq[: round(SEARCH_SECONDS * rate)]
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
    found: Broadcast | None = None
    delay_out = 0.0
    for tone in tones.times:
        expected = tone + FRAME_S - 74 / BIT_HZ
        first = max(0, round((expected - 0.0006) * rate))
        stop = min(samples.size, round((expected + _BCCH_SAMPLES / _SAMPLES_HZ + 0.0006) * rate))
        if stop <= first:
            continue
        cut = samples[first:stop] * np.exp(-2j * np.pi * offset / rate * np.arange(stop - first))
        aligned = signal.resample_poly(cut.astype(np.complex64), up, down)
        around = round((expected - first / rate) * _SAMPLES_HZ)
        if result := _aligned_block(aligned, around):
            start, fields = result
            fields["arfcn"] = arfcn
            delay = first / rate + start / _SAMPLES_HZ
            if found is None:
                found = fields
                delay_out = delay
            elif fields.get("bsic") == found.get("bsic"):
                if "neighbour_arfcn" in fields:
                    found["neighbour_arfcn"] = sorted(
                        {*found.get("neighbour_arfcn", ()), *fields["neighbour_arfcn"]}
                    )
                for key, value in fields.items():
                    if (
                        key not in ("frame_number", "bsic", "arfcn", "neighbour_arfcn")
                        and key not in found
                    ):
                        found.update({key: value})
    if found is None:
        return None
    return delay_out, found
