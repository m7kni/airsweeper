"""SIB1 only, 15 kHz CORESET zero, TS 38.213 tables 13-1 and 13-11."""

import numpy as np
from scipy import fft, signal

from airsweeper.listen_nr_broadcast import SUBBLOCK, _gold
from airsweeper.lte_sib import crc
from airsweeper.nr_search import broadcast, polar, syncs

# TS 38.212 §5.3.1 input interleaver and most reliable 63 positions for N=512.
# With E=432 the puncturing exclusions are below the selected positions.
# fmt: off
INPUT = [
    0, 3, 5, 7, 9, 10, 12, 14, 17, 18, 19, 21,
    22, 25, 26, 28, 31, 33, 37, 38, 39, 1, 4, 6,
    8, 11, 13, 15, 20, 23, 27, 29, 32, 34, 40, 2,
    16, 24, 30, 35, 41, 36, 42, 43, 44, 45, 46, 47,
    48, 49, 50, 51, 52, 53, 54, 55, 56, 57, 58, 59,
    60, 61, 62,
]
# fmt: on
# fmt: off
INFO = [
    247, 251, 253, 254, 255, 351, 367, 375, 379, 381, 382, 383,
    415, 431, 438, 439, 441, 442, 443, 444, 445, 446, 447, 462,
    463, 467, 469, 470, 471, 473, 474, 475, 476, 477, 478, 479,
    483, 485, 486, 487, 489, 490, 491, 492, 493, 494, 495, 496,
    497, 498, 499, 500, 501, 502, 503, 504, 505, 506, 507, 508,
    509, 510, 511,
]
# fmt: on

# TS 38.212 table 5.3.2-3, BG2 lifting set 5, (column, shift) pairs.
# fmt: off
ROWS = [
    [(0, 156), (1, 143), (2, 14), (3, 3), (6, 40), (9, 123), (10, 0), (11, 0)],
    [(0, 17), (3, 65), (4, 63), (5, 1), (6, 55), (7, 37), (8, 171), (9, 133), (11, 0), (12, 0)],
    [(0, 98), (1, 168), (3, 107), (4, 82), (8, 142), (10, 1), (12, 0), (13, 0)],
    [(1, 53), (2, 174), (4, 174), (5, 127), (6, 17), (7, 89), (8, 17), (9, 105), (10, 0), (13, 0)],
    [(0, 86), (1, 67), (11, 83), (14, 0)],
    [(0, 79), (1, 84), (5, 35), (7, 103), (11, 60), (15, 0)],
    [(0, 47), (5, 154), (7, 10), (9, 155), (11, 29), (16, 0)],
    [(1, 48), (5, 125), (7, 24), (11, 47), (13, 55), (17, 0)],
    [(0, 53), (1, 31), (12, 161), (18, 0)],
    [(1, 104), (8, 142), (10, 99), (11, 64), (19, 0)],
    [(0, 111), (1, 25), (6, 174), (7, 23), (20, 0)],
    [(0, 91), (7, 175), (9, 24), (13, 141), (21, 0)],
    [(1, 122), (3, 11), (11, 4), (22, 0)],
    [(0, 29), (1, 91), (8, 27), (13, 127), (23, 0)],
    [(1, 11), (6, 145), (11, 8), (13, 166), (24, 0)],
    [(0, 137), (10, 103), (11, 40), (25, 0)],
    [(1, 78), (9, 158), (11, 17), (12, 165), (26, 0)],
    [(1, 134), (5, 23), (11, 62), (12, 163), (27, 0)],
    [(0, 173), (6, 31), (7, 22), (28, 0)],
    [(0, 13), (1, 135), (10, 145), (29, 0)],
    [(1, 128), (4, 52), (11, 173), (30, 0)],
    [(0, 156), (8, 166), (13, 40), (31, 0)],
    [(1, 18), (2, 163), (32, 0)],
    [(0, 110), (3, 132), (5, 150), (33, 0)],
    [(1, 113), (2, 108), (9, 61), (34, 0)],
    [(0, 72), (5, 136), (35, 0)],
    [(2, 36), (7, 38), (12, 53), (13, 145), (36, 0)],
    [(0, 42), (6, 104), (37, 0)],
    [(1, 64), (2, 24), (5, 149), (38, 0)],
    [(0, 139), (4, 161), (39, 0)],
    [(2, 84), (5, 173), (7, 93), (9, 29), (40, 0)],
    [(1, 117), (13, 148), (41, 0)],
    [(0, 116), (5, 73), (12, 142), (42, 0)],
    [(2, 105), (7, 137), (10, 29), (43, 0)],
    [(0, 11), (12, 41), (13, 162), (44, 0)],
    [(1, 126), (5, 152), (11, 172), (45, 0)],
    [(0, 73), (2, 154), (7, 129), (46, 0)],
    [(10, 167), (13, 38), (47, 0)],
    [(1, 112), (5, 7), (11, 19), (48, 0)],
    [(0, 109), (7, 6), (12, 105), (49, 0)],
    [(2, 160), (10, 156), (13, 82), (50, 0)],
    [(1, 132), (5, 6), (11, 8), (51, 0)],
]
# fmt: on


def dci(soft):
    """TS 38.212 §7.3.1 format 1_0. Check SI-RNTI CRC24C and the SIB1 indicator."""
    n = 512
    a = np.empty(n)
    if len(soft) < n:
        w = np.pad(soft, (n - len(soft), 0))
    else:
        w = np.bincount(np.arange(len(soft)) % n, weights=soft)

    a.reshape(32, 16)[SUBBLOCK] = w.reshape(32, 16)
    b = np.zeros(63, int)
    b[INPUT] = polar(a, INFO)
    if crc(np.r_[np.ones(24, int), b], 0x1B2B117) == 65535 and b[23] == 0:
        bits = "".join(map(str, b.tolist()))
        length, start = divmod(int(bits[:11], 2), 48)
        if start + length >= 48:
            start, length = 47 - start, 48 - length
        if start + length >= 48:
            return None
        return (
            start,
            length + 1,
            int(bits[11:15], 2),
            int(bits[15]),
            int(bits[16:21], 2),
            int(bits[21:23], 2),
        )


def control(grid, pci, slot):
    """TS 38.211 §7.3.2 interleaved REG bundles, aggregation levels four and eight."""
    q = 1 - 2 * _gold(((1 << 17) * (14 * slot + 1) * (2 * pci + 1) + 2 * pci) % (1 << 31), 288)
    h = grid[1::4] * (q[::2] - 1j * q[1::2])
    if not np.any(h):
        return None
    h = np.interp(np.arange(576), np.arange(1, 576, 4), h)
    z = (grid * h.conj()).reshape(8, 72)[:, np.arange(72) % 4 != 1]
    for L in [4, 8]:
        for j in range(0, 8, L):
            idx = np.arange(j, j + L)
            d = z[np.sort((idx // 2 + 4 * (idx % 2) + pci) % 8)].ravel()
            llr = np.column_stack((d.real, d.imag)).ravel() * (1 - 2 * _gold(pci, len(d) * 2))
            grant = dci(llr)
            if grant:
                return grant
    return None


def decode(llr, rv=0):
    """TS 38.212 §§5.3.2 and 5.4.2. Layered normalised min-sum with CRC16."""
    z = 88
    word = np.zeros(52 * z)
    word[824:880] = abs(llr).max() * 100
    idx = np.roll(np.arange(2 * z, 52 * z), -[0, 13, 25, 43][rv] * z)
    idx = idx[(idx < 824) | (idx >= 880)]
    np.add.at(word, np.resize(idx, len(llr)), llr.reshape(-1, 2).T.ravel())
    checks = [np.array([c * z + (np.arange(z) + s) % z for c, s in row]) for row in ROWS]
    previous = [np.zeros_like(row, dtype=float) for row in checks]
    for _ in range(15):
        for j, row in enumerate(checks):
            v = word[row] - previous[j]
            sign = np.where(v >= 0, 1, -1)
            a, b = np.partition(abs(v), 1, axis=0)[:2]
            previous[j] = 0.8 * sign.prod(0) * sign * np.where(abs(v) == a, b, a)
            word[row] = v + previous[j]
        bits = (word[:824] < 0).astype(int)
        if bits.any() and crc(bits, 0x11021) == 0:
            return bits[:-16]
    return None


def pdsch(iq, rate, centre, low, pos, slot, pci, grant, position):
    """TS 38.211 §§5.4 and 7.4.1. Undo symbol phase and estimate gains from DM-RS."""
    first, run, _, _, _, rv = grant
    a = low + 288 * 15000
    chunk = iq[pos : pos + rate // 1000] * np.exp(-2j * np.pi * a * np.arange(rate // 1000) / rate)
    y = signal.resample(chunk, 15360)
    starts = np.arange(14) * 1096 + 8 * (np.arange(14) // 7)
    grid = fft.fft(y[starts[:, None] + np.arange(1024)])[:, np.arange(-288, 288)] * np.exp(
        2j * np.pi * (centre + a) * starts[:, None] / 15360000
    )
    dmrs = [position, 7, 11]
    gain = []
    for t in dmrs:
        q = 1 - 2 * _gold(
            ((1 << 17) * (14 * slot + t + 1) * (2 * pci + 1) + 2 * pci) % (1 << 31), 576
        )
        h = grid[t, ::2] * (q[::2] - 1j * q[1::2])
        h = h[first * 6 : (first + run) * 6]
        gain.append(np.interp(np.arange(run * 12), np.arange(0, run * 12, 2), h))
    vals = []
    for t in range(1, 14):
        if t in dmrs:
            continue
        h = gain[np.argmin(abs(np.array(dmrs) - t))]
        vals.extend(grid[t, first * 12 : (first + run) * 12] * h.conj())
    d = np.array(vals)
    llr = np.column_stack((d.real, d.imag)).ravel() * (
        1 - 2 * _gold((65535 << 15) + pci, len(d) * 2)
    )
    return decode(llr, rv)


def fields(bits):
    """TS 38.331 SIB1 unaligned PER. Read the first PLMN identity group."""
    pos = 0

    def take(n):
        nonlocal pos
        pos += n
        if pos > len(bits):
            raise ValueError
        return int("".join(map(str, bits[pos - n : pos].tolist())), 2)

    def digits(n):
        value = "".join(str(take(4)) for _ in range(n))
        if len(value) != n:
            raise ValueError
        return value

    try:
        if take(2) != 1:
            return None
        selection, failure, scheduling, common = [take(1) for _ in range(4)]
        take(7)
        if selection:
            offset, sul, quality, qualoffset = [take(1) for _ in range(4)]
            take(6 + 3 * offset + 6 * sul + 5 * quality + 3 * qualoffset)
        extension = take(1)
        take(1)
        groups = take(4) + 1
        extra, tac, ran = [take(1) for _ in range(3)]
        count = take(4) + 1
        if max(groups, count) > 12:
            return None
        networks = []
        mcc = ""
        for _ in range(count):
            if take(1):
                mcc = digits(3)
            if not mcc:
                return None
            networks.append(mcc + digits(2 + take(1)))
        result = {"plmn": networks[0], "plmns": networks}
        if tac:
            result["tac"] = take(24)
        if ran:
            take(8)
        result["cell_id"] = take(36)
        take(1)
    except ValueError:
        return None
    if extension or extra or groups > 1 or not common:
        return result
    try:
        if failure:
            take(5 + 4 * take(1))
        if scheduling:
            if take(4):
                return result
            for _ in range(take(5) + 1):
                take(4)
                for _ in range(take(5) + 1):
                    tag = take(1)
                    take(1)
                    if take(1):
                        return result
                    take(4 + 5 * tag)
            take(4)
        take(6)
        for _ in range(take(3) + 1):
            present, power = take(1), take(1)
            if present:
                result.setdefault("band", take(10) + 1)
            if power:
                return result
        take(12)
        take(3)
        take(13)
        spacing = take(3)
        blocks = take(9) + 1
        # TS 38.104 table 5.3.2-1, FR1 at 15 kHz.
        widths = {25: 5, 52: 10, 79: 15, 106: 20, 133: 25, 160: 30, 216: 40, 270: 50}
        if spacing == 0 and blocks in widths:
            result["bandwidth_hz"] = widths[blocks] * 1000000
    except ValueError:
        return result
    return result


def sib1(iq, rate, centre, freq, pci, t, mib, beam):
    """Only Type0 common search space, DCI 1_0, SI-RNTI and SIB1 indicator."""
    m, sfn, half = mib
    index = m["coreset_zero"]
    space = m["search_space_zero"]
    if m["k_ssb"] >= 24:
        return {"sib1": "no associated SIB1"}
    if m["common_scs_hz"] != 15000 or index not in (6, 7) or space not in (2, 8):
        return {"sib1": "unsupported control region"}
    low = freq - centre - (120 + m["k_ssb"] + (12 if index == 6 else 16) * 12) * 15000
    ssb = [2, 8, 16, 22][beam]
    start = (t - (ssb * 274 + 20 + 2 * (ssb // 7)) - 3840 * (5 * half + 10 * (sfn % 2))) % 76800
    slot = 2 + beam if space == 2 else 2 * beam
    for period in range(20):
        for sl in (slot, slot + 1):
            pos = round((start + 3840 * sl + 17) * rate / 3840000) + period * (rate // 50)
            if pos + rate // 1000 > len(iq):
                return {"sib1": "no checked SIB1"}
            # Treat uncovered control resources as erasures. Never use wrapped samples.
            n = rate // 1000
            chunk = iq[pos : pos + n] * np.exp(
                -2j * np.pi * (low + 288 * 15000) * np.arange(n) / rate
            )
            grid = fft.fft(signal.resample(chunk, 15360)[:1024])[np.arange(-288, 288)]
            grid[abs(low + np.arange(576) * 15000) >= rate / 2] = 0
            grant = control(grid, pci, sl)
            if grant is None:
                continue
            first, run, row, distributed, mcs, _ = grant
            if distributed:
                return {"sib1": "unsupported interleaved allocation"}
            if low + first * 180000 < -rate / 2 or low + (first + run) * 180000 > rate / 2:
                return {"sib1": "recording too narrow for allocation"}
            # TS 38.214 default A row 12, QPSK rate 120/1024, 120 RE per RB.
            # TS 38.214 small TBS table gives 808 payload bits, plus CRC16. BG2 uses Z=88.
            if row != 11 or mcs != 0 or run != 28:
                return {"sib1": "unsupported transport profile"}
            bits = pdsch(iq, rate, centre, low, pos, sl, pci, grant, m["dmrs_type_a_position"])
            if bits is not None and (result := fields(bits)):
                return result
    return {"sib1": "no checked SIB1"}


def nr_cells(iq, rate, centre):
    """Only publish checked SSBs and their associated checked SIB1 fields."""

    for freq, pci, t, y in syncs(iq, rate, centre):
        result = broadcast(y, t, pci)
        if result:
            mib, beam = result
            yield {
                "frequency_hz": freq,
                "pci": pci,
                **mib[0],
                **sib1(iq, rate, centre, freq, pci, t, mib, beam),
            }
