"""Read FR1 SIB1 only, from Type0-PDCCH and a checked SI-RNTI transport block."""

from bisect import bisect_left
from functools import lru_cache

import numpy as np
from scipy import fft, signal

from airsweeper.listen_nr_broadcast import SUBBLOCK, _gold
from airsweeper.lte_sib import crc
from airsweeper.nr_coding_tables import BG1, BG2, INPUT_INTERLEAVER, POLAR_RELIABILITY
from airsweeper.nr_search import checked_blocks, polar

# TS 38.213 tables 13-1 to 13-6, pattern 1. (RBs, symbols, offset in RBs).
CORESET_15 = (
    tuple((24, d, f) for d in (2, 3) for f in (0, 2, 4))
    + tuple((48, d, f) for d in (1, 2, 3) for f in (12, 16))
    + ((96, 1, 38), (96, 2, 38), (96, 3, 38))
)
# Table 13-2: SS/PBCH 15 kHz, PDCCH 30 kHz.
CORESET_15_30 = tuple((24, d, f) for d in (2, 3) for f in (5, 6, 7, 8)) + tuple(
    (48, d, f) for d in (1, 2, 3) for f in (18, 20)
)
# Table 13-3: SS/PBCH 30 kHz, PDCCH 15 kHz.
CORESET_30_15 = tuple((48, d, f) for d in (1, 2, 3) for f in (2, 6)) + tuple(
    (96, d, 28) for d in (1, 2, 3)
)
CORESET_30 = tuple((24, d, f) for d in (2, 3) for f in range(5)) + tuple(
    (48, d, f) for d in (1, 2) for f in (12, 14, 16)
)
CORESET_30_WIDE = (
    (24, 2, 0),
    (24, 2, 4),
    (24, 3, 0),
    (24, 3, 4),
    (48, 1, 0),
    (48, 1, 28),
    (48, 2, 0),
    (48, 2, 28),
    (48, 3, 0),
    (48, 3, 28),
)
# Table 13-11. (O in ms, two times M, first symbol; -1 means duration for odd beams).
SPACES = (
    (0, 2, 0),
    (0, 1, -1),
    (2, 2, 0),
    (2, 1, -1),
    (5, 2, 0),
    (5, 1, -1),
    (7, 2, 0),
    (7, 1, -1),
    (0, 4, 0),
    (5, 4, 0),
    (0, 2, 1),
    (0, 2, 2),
    (2, 2, 1),
    (2, 2, 2),
    (5, 2, 1),
    (5, 2, 2),
)
# TS 38.214 clauses 5.1.2 and 5.1.3, default time allocation, QPSK and small TBS.
# Default A, normal CP: (mapping A, start, length), for dmrs-TypeA-Position=2.
TIME = (
    (True, 2, 12),
    (True, 2, 10),
    (True, 2, 9),
    (True, 2, 7),
    (True, 2, 5),
    (False, 9, 4),
    (False, 4, 4),
    (False, 5, 7),
    (False, 5, 2),
    (False, 9, 2),
    (False, 12, 2),
    (True, 1, 13),
    (True, 1, 6),
    (True, 2, 4),
    (False, 4, 7),
    (False, 8, 4),
)
QPSK_RATES = (120, 157, 193, 251, 308, 379, 449, 526, 602, 679)
# fmt: off
SMALL_TBS = (
    24, 32, 40, 48, 56, 64, 72, 80, 88, 96, 104, 112, 120, 128, 136, 144,
    152, 160, 168, 176, 184, 192, 208, 224, 240, 256, 272, 288, 304, 320,
    336, 352, 368, 384, 408, 432, 456, 480, 504, 528, 552, 576, 608, 640,
    672, 704, 736, 768, 808, 848, 888, 928, 984, 1032, 1064, 1128, 1160,
    1192, 1224, 1256, 1288, 1320, 1352, 1416, 1480, 1544, 1608, 1672, 1736,
    1800, 1864, 1928, 2024, 2088, 2152, 2216, 2280, 2408, 2472, 2536, 2600,
    2664, 2728, 2792, 2856, 2976, 3104, 3240, 3368, 3496, 3624, 3752, 3824,
)
# fmt: on
# TS 38.212 table 5.3.2-1. All Zc are powers of two times one of these roots.
LIFTS = sorted(
    (z, group)
    for group, root in enumerate((2, 3, 5, 7, 9, 11, 13, 15))
    for power in range(8)
    if (z := root << power) <= 384
)


@lru_cache(maxsize=12)
def _dci_layout(k, e):
    # K=61/63/65 and E=432/864/1728 always give N=512. Only AL4 is punctured.
    order = np.arange(512).reshape(32, 16)[SUBBLOCK].ravel()
    allowed = POLAR_RELIABILITY
    if e < 512:
        punctured = set(order[: 512 - e]) | set(range(384 - e // 2))
        allowed = [i for i in allowed if i not in punctured]
    return order, sorted(allowed[-k:]), [i - (164 - k) for i in INPUT_INTERLEAVER if i >= 164 - k]


def dci(soft, blocks):
    """TS 38.212 §7.3: require SI-RNTI CRC24C and the SIB1 indicator in format 1_0."""
    riv_bits = (blocks * (blocks + 1) // 2 - 1).bit_length()
    k = riv_bits + 52
    order, info, unpermute = _dci_layout(k, len(soft))
    a = np.empty(512)
    a[order] = (
        np.pad(soft, (512 - len(soft), 0))
        if len(soft) < 512
        else np.bincount(np.arange(len(soft)) % 512, weights=soft)
    )
    b = np.empty(k, int)
    b[unpermute] = polar(a, info)
    if b[riv_bits + 12] or crc(np.r_[np.ones(24, int), b], 0x1B2B117) != 65535:
        return None
    bits = "".join(map(str, b.tolist()))
    riv = int(bits[:riv_bits], 2)
    if riv >= blocks * (blocks + 1) // 2:
        return None
    length, start = divmod(riv, blocks)
    if start + length >= blocks:
        start, length = blocks - 1 - start, blocks - length
    timed = bits[riv_bits : riv_bits + 12]
    return (
        start,
        length + 1,
        int(timed[:4], 2),
        timed[4] == "1",
        int(timed[5:10], 2),
        int(timed[10:12], 2),
    )


def _dmrs(slot, symbol, pci, count):
    seed = ((1 << 17) * (14 * slot + symbol + 1) * (2 * pci + 1) + 2 * pci) % (1 << 31)
    q = 1 - 2 * _gold(seed, 2 * count)
    return q[::2] - 1j * q[1::2]


def control(grid, pci, slot, first_symbol):
    """TS 38.211 §7.3.2 and TS 38.213 table 10.1-1, CORESET zero."""
    duration, width = grid.shape
    blocks = width // 12
    cces = blocks * duration // 6
    bundles = 6 // duration  # time-first numbering of six REGs per bundle
    k = np.arange(12)
    pilots = k[1::4]
    data = k[k % 4 != 1]
    # Interpolate inside each REG, not across independently precoded bundles.
    gain = grid[:, 1::4] * np.array(
        [_dmrs(slot, first_symbol + t, pci, width // 4) for t in range(duration)]
    )
    gain = np.array([np.interp(data, pilots, h) for h in gain.reshape(-1, 3)])
    equal = grid.reshape(-1, 12)[:, data] * gain.conj()
    equal = equal.reshape(duration, blocks, 9)
    scrambling = 1 - 2 * _gold(pci, 16 * 108)
    for agg, maximum in ((4, 4), (8, 2), (16, 1)):
        count = min(maximum, cces // agg)
        for candidate in range(count):
            start = agg * (candidate * cces // (agg * count))
            j = np.arange(start, start + agg)
            mapped = (j // 2 + (cces // 2) * (j % 2) + pci) % cces
            rb = (np.sort(mapped)[:, None] * bundles + np.arange(bundles)).ravel()
            d = equal[:, rb].ravel()
            if np.any(d):
                llr = np.column_stack((d.real, d.imag)).ravel() * scrambling[: 2 * len(d)]
                if grant := dci(llr, blocks):
                    yield grant, rb


def transport_size(nre, rate):
    """TS 38.214 §5.1.3 transport block size for one QPSK layer, with rate scaled by 1024."""
    info = 2 * nre * rate
    if info <= 3824 * 1024:
        n = max(3, (info // 1024).bit_length() - 7)
        quantised = max(24, (info // (1024 << n)) << n)
        return SMALL_TBS[bisect_left(SMALL_TBS, quantised)]
    info -= 24 * 1024
    n = (info // 1024).bit_length() - 6
    quantised = max(3840, ((info + (512 << n)) // (1024 << n)) << n)
    limit = 3816 if rate <= 256 else 8424
    blocks = (quantised + 24 + limit - 1) // limit
    return 8 * blocks * ((quantised + 24 + 8 * blocks - 1) // (8 * blocks)) - 24


@lru_cache(maxsize=16)
def _ldpc_checks(bg1, z, group):
    axis = np.arange(z, dtype=np.int32)
    return [
        np.array([edge[0] * z + (axis + edge[1 + group]) % z for edge in row])
        for row in (BG1 if bg1 else BG2)
    ]


def _code_block(llr, bg1, used, z, group, rv, check):
    k = (22 if bg1 else 10) * z
    n = (68 if bg1 else 52) * z
    first = ((0, 17, 33, 56) if bg1 else (0, 13, 25, 43))[rv] * z
    idx = np.roll(np.arange(2 * z, n), -first)
    idx = idx[(idx < used) | (idx >= k)]
    word = np.bincount(np.resize(idx, len(llr)), weights=llr.reshape(-1, 2).T.ravel(), minlength=n)
    word[used:k] = abs(llr).max() * 100
    checks = _ldpc_checks(bg1, z, group)
    previous = [np.zeros_like(row, dtype=float) for row in checks]
    for _ in range(15):
        for j, row in enumerate(checks):
            v = word[row] - previous[j]
            sign = np.where(v >= 0, 1, -1)
            mag = abs(v)
            a, b = np.partition(mag, 1, axis=0)[:2]
            previous[j] = 0.8 * sign.prod(0) * sign * np.where(mag == a, b, a)
            word[row] = v + previous[j]
        bits = (word[:used] < 0).astype(np.int8)
        if (check == 0x1800063 or bits.any()) and crc(bits, check) == 0:
            return bits
    return None


def decode(llr, rv=0, size=808, rate=120):
    """TS 38.212 §§5.2.2, 5.3.2, 5.4.2 and 7.2: DL-SCH, without soft combining."""
    if not np.any(llr):
        return None
    tb_crc_size = 16 if size <= 3824 else 24
    check = 0x11021 if tb_crc_size == 16 else 0x1864CFB
    b = size + tb_crc_size
    bg1 = not (size <= 292 or (size <= 3824 and rate * 100 <= 67 * 1024) or rate <= 256)
    limit = 8448 if bg1 else 3840
    count = 1 if b <= limit else (b + limit - 25) // (limit - 24)
    cb_crc = 24 if count > 1 else 0
    used = b // count + cb_crc  # TBS quantisation makes B divisible by C.
    kb = 22 if bg1 else 10 if b > 640 else 9 if b > 560 else 8 if b > 192 else 6
    z, group = next((z, group) for z, group in LIFTS if kb * z >= used)
    base, extra = divmod(len(llr) // 2, count)
    pos = 0
    blocks = []
    for r in range(count):
        end = pos + 2 * (base + (r >= count - extra))
        if end == pos:
            return None
        bits = _code_block(llr[pos:end], bg1, used, z, group, rv, 0x1800063 if cb_crc else check)
        if bits is None:
            return None
        blocks.append(bits[: used - cb_crc])
        pos = end
    tb = np.concatenate(blocks)
    if tb.any() and crc(tb, check) == 0:
        return tb[:size]
    return None


def _rb_allocation(first, run, interleave, blocks):
    rb = np.arange(first, first + run)
    if interleave:
        # TS 38.211 §7.3.1 VRB-to-PRB mapping: Type0 SI-RNTI uses two-RB bundles.
        bundle = rb // 2
        rb = 2 * (bundle // 2 + (blocks // 4) * (bundle % 2)) + rb % 2
    # The transport symbols are mapped in virtual order, even when the
    # corresponding physical frequencies are not monotone.
    return rb


def _time_allocation(row, position, control_start, control_end):
    mapping_a, start, length = TIME[row]
    if position == 3:
        if row < 5:
            start, length = 3, length - 1
        elif row == 5:
            start = 10
        elif row == 6:
            start = 6
    end = start + length
    # TS 38.211 table 7.4.1.1.2-3, single-symbol pos2 DM-RS.
    if mapping_a:
        extra = () if end < 8 else (7,) if end < 10 else (6, 9) if end < 13 else (7, 11)
        dmrs = (position, *extra)
    else:
        first_dmrs = control_end if control_start <= start < control_end else start
        dmrs = (first_dmrs, first_dmrs + 4) if length == 7 else (first_dmrs,)
    return start, end, dmrs, not mapping_a and length == 2


def pdsch(grid, slot, pci, rb, grant, position, control_start, control_end, control_rb):
    """Extract one QPSK codeword and estimate gains from Type1 DM-RS, port 1000."""
    _, run, row, interleave, mcs, rv = grant
    start, end, dmrs, share = _time_allocation(row, position, control_start, control_end)
    if min(dmrs) < start or max(dmrs) >= end:
        return None
    carriers = (12 * rb[:, None] + np.arange(12)).ravel()
    used = np.ones((end - start, len(carriers)), dtype=bool)
    overlap = np.isin(carriers // 12, control_rb)
    for t in range(max(start, control_start), min(end, control_end)):
        used[t - start, overlap] = False
    estimates = []
    for t in dmrs:
        # A valid grant cannot put PDSCH DM-RS on top of its PDCCH.
        if control_start <= t < control_end and np.any(overlap):
            return None
        h = grid[t, carriers[::2]] * _dmrs(slot, t, pci, grid.shape[1] // 2)[carriers[::2] // 2]
        if interleave:
            # Estimate each physical RB on its own monotone pilot axis. Do
            # not interpolate across a jump to a different physical bundle.
            estimates.append(
                np.array(
                    [np.interp(np.arange(12), np.arange(0, 12, 2), rb) for rb in h.reshape(-1, 6)]
                ).ravel()
            )
        else:
            estimates.append(np.interp(carriers, carriers[::2], h))
        if share:
            used[t - start, ::2] = False
        else:
            used[t - start] = False
    nearest = abs(np.arange(start, end)[:, None] - np.array(dmrs)).argmin(axis=1)
    d = (grid[start:end, carriers] * np.array(estimates)[nearest].conj())[used]
    llr = np.column_stack((d.real, d.imag)).ravel() * (
        1 - 2 * _gold((65535 << 15) + pci, len(d) * 2)
    )
    rate = QPSK_RATES[mcs]
    re_per_rb = (end - start) * 12 - len(dmrs) * (6 if share else 12)
    return decode(llr, rv, transport_size(min(156, re_per_rb) * run, rate), rate)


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
        # TS 38.104 table 5.3.2-1, FR1 at 15 and 30 kHz.
        widths = (
            {25: 5, 52: 10, 79: 15, 106: 20, 133: 25, 160: 30, 216: 40, 270: 50},
            {
                11: 5,
                24: 10,
                38: 15,
                51: 20,
                65: 25,
                78: 30,
                106: 40,
                133: 50,
                162: 60,
                189: 70,
                217: 80,
                245: 90,
                273: 100,
            },
        )
        if spacing < len(widths) and blocks in widths[spacing]:
            result["bandwidth_hz"] = widths[spacing][blocks] * 1000000
    except ValueError:
        return result
    return result


def _slot_grid(iq, rate, centre, pos, spacing, low, width):
    """TS 38.211 §5.4, undo RF phase and erase control resources outside the capture."""
    slots_per_ms = spacing // 15000
    n = rate // (1000 * slots_per_ms)
    size = 1 << (width - 1).bit_length()
    base_rate = size * spacing
    mid = low + (width // 2) * spacing
    chunk = iq[pos : pos + n] * np.exp(-2j * np.pi * mid * np.arange(n) / rate)
    y = signal.resample(chunk, base_rate // (1000 * slots_per_ms))
    symbol = np.arange(14)
    cp = size * 9 // 128
    extra = size * slots_per_ms // 128
    starts = symbol * (size + cp) + cp + extra * (1 + symbol // (7 * slots_per_ms))
    fft_bins = np.arange(-width // 2, width // 2)
    grid = fft.fft(y[starts[:, None] + np.arange(size)])[:, fft_bins]
    grid *= np.exp(2j * np.pi * ((centre + mid) % base_rate) * starts[:, None] / base_rate)
    grid[:, abs(low + np.arange(width) * spacing) >= rate / 2] = 0
    return grid


def sib1(iq, rate, centre, freq, pci, t, mib, beam, spacing=15000):
    """Try only SIB1 occasions associated with a checked MIB."""
    m, sfn, half = mib
    index = m["coreset_zero"]
    space = m["search_space_zero"]
    if m["k_ssb"] >= 24:
        return {"sib1": "no associated SIB1"}
    common = m["common_scs_hz"]
    combo = (spacing, common)
    tables = {
        (15000, 15000): (CORESET_15,),
        (15000, 30000): (CORESET_15_30,),
        (30000, 15000): (CORESET_30_15,),
        (30000, 30000): (CORESET_30, CORESET_30_WIDE),
    }.get(combo)
    if tables is None:
        return {"sib1": "unsupported control region"}
    layouts = dict.fromkeys(table[index] for table in tables if index < len(table))
    if not layouts:
        return {"sib1": "unsupported control region"}
    ssb_ratio = spacing // 15000
    ratio = common // 15000
    frame_slots = 10 * ratio
    period_slots = 2 * frame_slots
    sample_ticks = 256 * common
    o, m2, symbol = SPACES[space]
    ssb = 14 * (beam // 2) + (8 if beam % 2 else 2)
    ssb_ticks = (ssb * 274 + 18 + 2 * ssb_ratio * (1 + ssb // (7 * ssb_ratio))) * common / spacing
    phase = (
        t * common / spacing
        - ssb_ticks
        - 3840 * (frame_slots // 2 * half + frame_slots * (sfn % 2))
    ) % (3840 * period_slots)
    first_slot = o * ratio + (beam * m2) // 2
    reason = "no checked SIB1"
    for k in range(-1, 20):
        for sl in (first_slot, first_slot + 1):
            pos = round((phase + 3840 * (sl + k * period_slots)) * rate / sample_ticks)
            if pos < 0 or pos + rate // (1000 * ratio) > len(iq):
                continue
            slot = sl % frame_slots
            for blocks, duration, offset in layouts:
                first = symbol if symbol >= 0 else duration * (beam % 2)
                last = first + duration
                low = freq - centre - 120 * spacing - offset * 12 * common - m["k_ssb"] * 15000
                grid = _slot_grid(iq, rate, centre, pos, common, low, 12 * blocks)
                for grant, control_rb in control(grid[first:last], pci, slot, first):
                    start, run, _, interleave, mcs, _ = grant
                    if mcs >= len(QPSK_RATES):
                        reason = "unsupported transport profile"
                        continue
                    rb = _rb_allocation(start, run, interleave, blocks)
                    if (
                        low + rb.min() * 12 * spacing < -rate / 2
                        or low + (rb.max() + 1) * 12 * spacing > rate / 2
                    ):
                        reason = "recording too narrow for allocation"
                        continue
                    bits = pdsch(
                        grid,
                        slot,
                        pci,
                        rb,
                        grant,
                        m["dmrs_type_a_position"],
                        first,
                        last,
                        control_rb,
                    )
                    if bits is not None and (result := fields(bits)):
                        return result
    return {"sib1": reason}


def nr_cells(iq, rate, centre):
    """Only publish checked SSBs and their associated checked SIB1 fields."""
    seen = set()
    for spacing in (15000, 30000):
        for freq, pci, t, mib, beam in checked_blocks(iq, rate, centre, spacing):
            if (freq, pci) in seen:
                continue
            seen.add((freq, pci))
            yield {
                "frequency_hz": freq,
                "pci": pci,
                **mib[0],
                **sib1(iq, rate, centre, freq, pci, t, mib, beam, spacing),
            }
