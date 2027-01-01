"""Metadata-only DVB-T2 P2 L1 reader, ETSI EN 302 755 V1.4.1.

Require complete L1-pre, its three checks, and agreement with independent P1.
Only expose PLP parameters if L1-post independently passes all its checks.
Never interpret the cells carrying the PLPs themselves.
"""

from dataclasses import dataclass
from fractions import Fraction
from functools import cache

import numpy as np
from numpy.typing import NDArray
from scipy import fft, signal

from airsweeper import dvbt2_fec, dvbt2_p1

# Table 65, elementary rate in Hz. The RF input may have a different rate.
_RATES = {1.7: 131e6 / 71, 5: 40e6 / 7, 6: 48e6 / 7, 7: 8e6, 8: 64e6 / 7, 10: 80e6 / 7}
MIN_RATE = int(np.ceil(0.85 * _RATES[1.7]))
# Table 22, in encoded order.
_GUARDS = ((1, 32), (1, 16), (1, 8), (1, 4), (1, 128), (19, 128), (19, 256))
# Table 66, normal positive outer carrier and extra carriers per side.
_CARRIERS = ((426, 0), (852, 0), (1704, 0), (3408, 48), (6816, 144), (13632, 288))
# Tables 53(a) through (f), from the most to least significant input bit.
_PERMUTATIONS = (
    ((4, 3, 2, 1, 0, 5, 6, 7, 8), (3, 2, 5, 0, 1, 4, 7, 8, 6)),
    ((0, 7, 5, 1, 8, 2, 6, 9, 3, 4), (3, 2, 7, 0, 1, 5, 8, 4, 9, 6)),
    ((7, 10, 5, 8, 1, 2, 4, 9, 0, 3, 6), (6, 2, 7, 10, 8, 0, 3, 4, 1, 9, 5)),
    ((5, 11, 3, 0, 10, 8, 6, 9, 2, 4, 1, 7), (8, 10, 7, 6, 0, 5, 2, 1, 3, 9, 4, 11)),
    ((8, 4, 3, 2, 0, 11, 1, 5, 12, 10, 6, 7, 9), (7, 9, 5, 3, 11, 1, 4, 0, 2, 12, 10, 8, 6)),
    ((6, 5, 0, 10, 8, 1, 11, 12, 2, 9, 4, 3, 13, 7),),
)
_TAPS = ((0, 4), (0, 3), (0, 2), (0, 1, 4, 6), (0, 1, 4, 5, 9, 11), (0, 1, 2, 12))
# Table H.1, in order of increasing FFT size. Always reserved in P2.
_RESERVED = (
    "116 130 134 157 182 256 346 478 479 532",
    "113 124 262 467 479 727 803 862 910 946 980 1201 1322 1342 1396 1397 1562 1565",
    (
        "104 116 119 163 170 173 664 886 1064 1151 1196 1264 1531 1736 1951 1960 2069 2098 "
        "2311 2366 2473 2552 2584 2585 2645 2774 2846 2882 3004 3034 3107 3127 3148 3191 3283 3289"
    ),
    (
        "106 109 110 112 115 118 133 142 163 184 206 247 445 461 503 565 602 656 766 800 922 "
        "1094 1108 1199 1258 1726 1793 1939 2128 2714 3185 3365 3541 3655 3770 3863 4066 4190 "
        "4282 4565 4628 4727 4882 4885 5143 5192 5210 5257 5261 5459 5651 5809 5830 5986 6020 "
        "6076 6253 6269 6410 6436 6467 6475 6509 6556 6611 6674 6685 6689 6691 6695 6698 6701"
    ),
    (
        "104 106 107 109 110 112 113 115 116 118 119 121 122 125 128 131 134 137 140 143 161 "
        "223 230 398 482 497 733 809 850 922 962 1196 1256 1262 1559 1691 1801 1819 1937 2005 "
        "2095 2308 2383 2408 2425 2428 2479 2579 2893 2902 3086 3554 4085 4127 4139 4151 4163 "
        "4373 4400 4576 4609 4952 4961 5444 5756 5800 6094 6208 6658 6673 6799 7208 7682 8101 "
        "8135 8230 8692 8788 8933 9323 9449 9478 9868 10192 10261 10430 10630 10685 10828 "
        "10915 10930 10942 11053 11185 11324 11369 11468 11507 11542 11561 11794 11912 11974 "
        "11978 12085 12179 12193 12269 12311 12758 12767 12866 12938 12962 12971 13099 13102 "
        "13105 13120 13150 13280 13282 13309 13312 13321 13381 13402 13448 13456 13462 13463 "
        "13466 13478 13492 13495 13498 13501 13502 13504 13507 13510 13513 13514 13516"
    ),
    (
        "104 106 107 109 110 112 113 115 118 121 124 127 130 133 136 139 142 145 148 151 154 "
        "157 160 163 166 169 172 175 178 181 184 187 190 193 196 199 202 205 208 211 404 452 "
        "455 467 509 539 568 650 749 1001 1087 1286 1637 1823 1835 1841 1889 1898 1901 2111 "
        "2225 2252 2279 2309 2315 2428 2452 2497 2519 3109 3154 3160 3170 3193 3214 3298 3331 "
        "3346 3388 3397 3404 3416 3466 3491 3500 3572 4181 4411 4594 4970 5042 5069 5081 5086 "
        "5095 5104 5320 5465 5491 6193 6541 6778 6853 6928 6934 7030 7198 7351 7712 7826 7922 "
        "8194 8347 8350 8435 8518 8671 8861 8887 9199 9980 10031 10240 10519 10537 10573 10589 "
        "11078 11278 11324 11489 11642 12034 12107 12184 12295 12635 12643 12941 12995 13001 "
        "13133 13172 13246 13514 13522 13939 14362 14720 14926 15338 15524 15565 15662 15775 "
        "16358 16613 16688 16760 17003 17267 17596 17705 18157 18272 18715 18994 19249 19348 "
        "20221 20855 21400 21412 21418 21430 21478 21559 21983 21986 22331 22367 22370 22402 "
        "22447 22535 22567 22571 22660 22780 22802 22844 22888 22907 23021 23057 23086 23213 "
        "23240 23263 23333 23369 23453 23594 24143 24176 24319 24325 24565 24587 24641 24965 "
        "25067 25094 25142 25331 25379 25465 25553 25589 25594 25655 25664 25807 25823 25873 "
        "25925 25948 26002 26008 26102 26138 26141 26377 26468 26498 26510 26512 26578 26579 "
        "26588 26594 26597 26608 26627 26642 26767 26776 26800 26876 26882 26900 26917 26927 26951 26957 "
        "26960 26974 26986 27010 27013 27038 27044 27053 27059 27061 27074 27076 27083 27086 "
        "27092 27094 27098 27103 27110 27115 27118 27119 27125 27128 27130 27133 27134 27140 "
        "27143 27145 27146 27148 27149"
    ),
)
_FRAME_PN = "4DC2"  # first 16 bits of table 56; at most 16 P2 symbols


@dataclass(frozen=True, slots=True)
class PLP:
    """Public configuration and current block count for one physical layer pipe."""

    plp_id: int
    plp_type: int
    payload_type: str | None
    code_rate: str | None
    modulation: str | None
    fec_type: str | None
    rotation: bool
    blocks: int


@dataclass(frozen=True, slots=True)
class L1Pre:
    """Checked signalling, with no transport or service payload."""

    cell_id: int
    network_id: int
    t2_system_id: int
    fft: str
    guard: str
    bandwidth_mhz: float
    extended_carriers: bool
    p1_s1: str
    p1_s2: str
    plps: tuple[PLP, ...] | None = None


@cache
def _permutation(size: int, count: int, odd: bool) -> NDArray[np.intp]:
    index = size.bit_length() - 11
    order = _PERMUTATIONS[index][int(odd) if size != 32768 else 0]
    mask = sum(1 << tap for tap in _TAPS[index])
    register = 0
    h = []
    for i in range(size):
        if i == 2:
            register = 1
        elif i > 2:
            register = (register >> 1) | (((register & mask).bit_count() & 1) << (len(order) - 1))
        value = (i % 2) * (size // 2)
        for bit, dest in enumerate(reversed(order)):
            value |= ((register >> bit) & 1) << dest
        if value < count:
            h.append(value)
    result = np.asarray(h, dtype=np.intp)
    return result if size == 32768 else np.argsort(result)


@cache
def _reference(count: int) -> NDArray[np.float32]:
    # Symbol-level PRBS: x**11 + x**2 + 1, first 11 output bits one.
    bits = np.ones(count, dtype=np.uint8)
    for i in range(11, count):
        bits[i] = bits[i - 9] ^ bits[i - 11]
    return 1 - 2 * bits.astype(np.float32)


@cache
def _grid(size: int, extended: bool, miso: bool):
    index = size.bit_length() - 11
    normal, extra = _CARRIERS[index]
    edge = extra if extended else 0
    outer = normal + edge
    k = np.arange(2 * outer + 1)
    spacing = 6 if size == 32768 and not miso else 3
    pilots = (k % spacing == 0) | (k < edge) | (k > 2 * outer - edge)
    reserved = np.fromstring(_RESERVED[index], dtype=int, sep=" ") + edge
    if miso:
        ends = np.array([1, 2, 2 * normal - 2, 2 * normal - 1]) + edge
        adjacent = reserved + np.where(reserved % 3 == 1, 1, -1)
        pilots[np.r_[ends, adjacent]] = True
    data = k[~pilots & ~np.isin(k, reserved)]
    pilot = k[pilots & ~np.isin(k, reserved)]
    reference = _reference(2 * (normal + extra) + 1)[extra - edge : extra - edge + k.size]
    return outer, pilot, data, reference


def _equalize(cells, pilot, data, signs, size, miso):
    scale = np.sqrt(37 if size == 32768 and not miso else 31) / 5
    response = cells[pilot] * signs[pilot] / scale
    samples = cells[data]
    if not miso:
        h = np.interp(data, pilot, response)
        return samples * h.conj() / np.maximum(abs(h) ** 2, 1e-20)
    # The two pilot sets observe H1 + H2 and H1 - H2 respectively.
    plus, minus = pilot % 6 == 0, pilot % 6 == 3
    a = np.interp(data, pilot[plus], response[plus])
    b = np.interp(data, pilot[minus], response[minus])
    h1, h2 = (a + b) / 2, (a - b) / 2
    h10, h11 = h1[::2], h1[1::2].conj()
    h20, h21 = h2[::2], h2[1::2].conj()
    y0, y1 = samples[::2], samples[1::2].conj()
    det = h10 * h11 + h20 * h21
    det[np.abs(det) < 1e-20] = np.inf
    out = np.empty(samples.shape, dtype=np.complex128)
    out[::2] = (h11 * y0 + h20 * y1) / det
    out[1::2] = ((h10 * y1 - h21 * y0) / det).conj()
    return out


def _p2(iq, p1: dvbt2_p1.P1, size: int, guard: int):
    # Table 51. 16K and 32K each have one P2 symbol.
    count = max(1, 16384 // size)
    width = size + guard
    first = p1.start + 2048
    end = first + count * width
    if end > len(iq):
        return None
    rows = iq[first:end].reshape(count, width)
    early, late = rows[:, :guard], rows[:, -guard:]
    turn = np.vdot(early, late)
    if abs(turn) <= 0.3 * float(np.sum(abs(early) ** 2 + abs(late) ** 2)):
        return None
    # Refine P1's offset to the phase at the end of the P2 cyclic prefix.
    fraction = np.angle(turn) / (2 * np.pi)
    bins = fraction + round(p1.offset_bins * size / 1024 - fraction)
    at = np.arange(count * width).reshape(count, width)[:, guard:]
    correction = np.exp(-2j * np.pi * bins / size * at)
    return fft.fft(rows[:, guard:] * correction, axis=1)


def _guard_codes(p1: dvbt2_p1.P1, size: int) -> tuple[int, ...]:
    if size <= 4096:
        return (1, 2, 3) if size == 1024 else (0, 1, 2, 3)
    if size == 16384 and not p1.lite:
        return tuple(range(7))
    if p1.s2 >> 1 in (1, 4, 5):
        return (0, 1, 2) if size == 32768 else (0, 1, 2, 3)
    return (4, 5, 6)


def _take(bits, first: int, width: int) -> int:
    return int.from_bytes(np.packbits(bits[first : first + width]).tobytes(), "big") >> (-width % 8)


def _post_bits(cells, modulation: int):
    if modulation == 0:
        return (cells.real < 0).astype(np.uint8)
    # Tables 14 and 15: axes are sign, magnitude, then inner/outer subpair.
    axes = np.column_stack((cells.real, cells.imag))
    hard = [axes < 0]
    if modulation >= 2:
        level = abs(axes) * np.sqrt(10 if modulation == 2 else 42)
        hard.append(level < (2 if modulation == 2 else 4))
        if modulation == 3:
            hard.append((level >= 2) & (level < 6))
    coded = np.hstack(hard).astype(np.uint8)
    if modulation == 1:
        return coded.ravel()
    # Undo Table 13(a) demultiplexing, then the block interleaver (Table 44).
    order = (7, 1, 4, 2, 5, 3, 6, 0) if modulation == 2 else (11, 7, 3, 10, 6, 2, 9, 5, 1, 8, 4, 0)
    return coded.reshape(-1, len(order))[:, order].T.ravel()


def _plps(bits, *, rf: int, mixed: bool, lite: bool, repetition: bool, extension: bool):
    # Figures 27 and 28: skip RF and auxiliary details, which are not needed
    # to describe the PLPs. The dynamic list repeats the IDs in the same order.
    count, aux = _take(bits, 15, 8), _take(bits, 23, 4)
    first = 35 + 35 * rf + 34 * mixed
    dynamic = first + 89 * count + 32 + 32 * aux
    stop = dynamic + (79 + 48 * (count + aux)) * (1 + repetition)
    if not count or not rf or stop > len(bits) or (not extension and stop != len(bits)):
        return None
    out = []
    ids = set()
    for i in range(count):
        field = bits[first + 89 * i : first + 89 * (i + 1)]
        group = dynamic + 71 + 48 * i
        plp_id, kind = _take(field, 0, 8), _take(field, 8, 3)
        if plp_id in ids or _take(bits, group, 8) != plp_id:
            return None
        ids.add(plp_id)
        if kind > 2:
            continue  # Table 30 reserves the rest of the loop for these types.
        code = _take(field, 36, 3)
        rates = (
            ("1/2", "3/5", "2/3", "3/4", None, None, "1/3", "2/5")
            if lite
            else ("1/2", "3/5", "2/3", "3/4", "4/5", "5/6", None, None)
        )
        payload, modulation, fec = _take(field, 11, 5), _take(field, 39, 3), _take(field, 43, 2)
        out.append(
            PLP(
                plp_id,
                kind,
                ("gfps", "gcs", "gse", "ts")[payload] if payload < 4 else None,
                rates[code],
                ("qpsk", "16qam", "64qam", "256qam")[modulation] if modulation < 4 else None,
                ("16k", "64k")[fec] if fec < 2 else None,
                bool(_take(field, 42, 1)),
                _take(bits, group + 30, 10),
            )
        )
    return tuple(out)


def _post(parts, info: bytes, p1: dvbt2_p1.P1) -> tuple[PLP, ...] | None:
    header = np.unpackbits(np.frombuffer(info, dtype=np.uint8))
    modulation = _take(header, 24, 4)
    if modulation > 3 or info[3] & 15:
        return None  # Reserved code rate, FEC or modulation.
    cells = _take(header, 32, 18)
    length = _take(header, 50, 18)
    block_count = (length + 32 + 7031) // 7032
    size = (length + 32 + block_count - 1) // block_count
    order = (1, 2, 4, 6)[modulation]
    multiple = max(2, len(parts)) * order
    puncture = max(multiple - 1, 6 * (7032 - size) // 5)
    coded = (size + 168 + 9000 - puncture + multiple - 1) // multiple * multiple
    if cells != coded // order * block_count or (p1.lite and block_count != 1):
        return None
    stop = (1840 + cells) // len(parts)
    if stop > len(parts[0]):
        return None
    symbols = np.stack([row[1840 // len(parts) : stop] for row in parts], axis=1).ravel()
    decoded = []
    for block in symbols.reshape(block_count, -1):
        bits = dvbt2_fec.post_block(_post_bits(block, modulation), size, modulation)
        if bits is None:
            return None
        decoded.append(bits ^ dvbt2_fec.post_scramble(size) if header[162] else bits)
    bits = np.concatenate(decoded)
    if bits[length + 32 :].any() or not dvbt2_fec.post_crc(bits[: length + 32]):
        return None
    return _plps(
        bits[:length],
        rf=_take(header, 152, 3),
        mixed=p1.mixed,
        lite=p1.lite,
        repetition=bool(header[16]),
        extension=bool(header[151]),
    )


def _pre(iq, p1: dvbt2_p1.P1, width: float) -> L1Pre | None:
    if (size := p1.fft) is None:
        return None
    for guard_code in _guard_codes(p1, size):
        n, d = _GUARDS[guard_code]
        rows = _p2(iq, p1, size, size * n // d)
        if rows is None:
            continue
        for extended in (False, True) if size >= 8192 else (False,):
            edge, pilot, data, signs = _grid(size, extended, p1.miso)
            spectrum = rows[:, np.arange(-edge, edge + 1)]
            parts = []
            flips = np.unpackbits(np.frombuffer(bytes.fromhex(_FRAME_PN), dtype=np.uint8))
            for index, row in enumerate(spectrum):
                equalized = _equalize(
                    row, pilot, data, signs * (1 - 2 * int(flips[index])), size, p1.miso
                )
                addresses = _permutation(size, data.size, bool(index % 2))
                parts.append(equalized[addresses])
            pre = [part[: 1840 // len(rows)].real < 0 for part in parts]
            bits = np.stack(pre, axis=1).astype(np.uint8).ravel()
            info = dvbt2_fec.pre(bits)
            if info is None or info[0] > 2:
                continue
            if info[1] != (int(extended) << 7) | (p1.s1 << 4) | p1.s2:
                continue
            if info[2] >> 4 & 7 != guard_code:
                continue
            return L1Pre(
                int.from_bytes(info[10:12], "big"),
                int.from_bytes(info[12:14], "big"),
                int.from_bytes(info[14:16], "big"),
                f"{size // 1024}k",
                f"{n}/{d}",
                width,
                extended,
                f"{p1.s1:03b}",
                f"{p1.s2:04b}",
                _post(parts, info, p1),
            )
    return None


def search(
    iq: NDArray[np.complex64], rate: int, *, bandwidth_mhz: float | None = None
) -> L1Pre | None:
    """Check P1 and P2 in the first 270 ms of a tuned contiguous channel."""
    if rate <= 0:
        return None
    # A whole T2 frame is at most 250 ms. Retain room for the following P2.
    cut = iq[: rate * 270 // 1000]
    widths = (bandwidth_mhz,) if bandwidth_mhz is not None else (8, 7, 6, 5, 1.7, 10)
    for width in widths:
        if width not in _RATES:
            continue
        target = _RATES[width]
        if rate < 0.85 * target or cut.size * target < 18432 * rate:
            continue
        ratio = Fraction(target / rate).limit_denominator(4096)
        if abs(float(ratio) * rate / target - 1) > 2e-6:
            continue
        samples = signal.resample_poly(cut, ratio.numerator, ratio.denominator)
        for first in range(0, len(samples) - 2047, 131072):
            for p1 in dvbt2_p1.search(samples[first : first + 131072 + 2047]):
                if reading := _pre(samples[first:], p1, width):
                    return reading
    return None
