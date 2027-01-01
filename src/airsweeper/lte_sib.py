"""SI-RNTI only, SIB1 in subframe five. TS 36.211 §§6.4, 6.7-6.9."""

from math import ceil

import numpy as np

from airsweeper.lte_search import BLOCKS, channels, convolution, permutation, signs, soft, subframes

# TS 36.213 table 7.1.7.2.1-1, columns 2 and 3.
TBS = (
    (
        32,
        56,
        72,
        104,
        120,
        144,
        176,
        224,
        256,
        296,
        328,
        376,
        440,
        488,
        552,
        600,
        632,
        696,
        776,
        840,
        904,
        1000,
        1064,
        1128,
        1192,
        1256,
        1480,
    ),
    (
        56,
        88,
        144,
        176,
        208,
        224,
        256,
        328,
        392,
        456,
        504,
        584,
        680,
        744,
        840,
        904,
        968,
        1064,
        1160,
        1288,
        1384,
        1480,
        1608,
        1736,
        1800,
        1864,
        2216,
    ),
)


def crc(bits, poly):
    value = 0
    for bit in bits:
        value = (value << 1) | int(bit)
        if value >= 1 << (poly.bit_length() - 1):
            value ^= poly
    return value


def control(grid, h, pci, phich, mi=1):
    width = grid.shape[1]
    blocks = width // 12
    first = np.arange(width).reshape(-1, 6)[:, np.arange(6) % 3 != pci % 3]
    cf = (pci + np.arange(4) * blocks // 2) % (2 * blocks)
    llr = soft(grid, h, first[cf].ravel()) * signs(6 * (2 * pci + 1) * 512 + pci, 32)
    codes = np.where(np.arange(32) % 3 == np.arange(3)[:, None], 1, -1)
    scores = codes @ llr
    if max(scores) <= 0.45 * abs(llr).sum():
        return None
    count = int(scores.argmax()) + 1 + int(blocks <= 10)
    groups = mi * ceil((1 / 6, 1 / 2, 1, 2)[phich % 4] * blocks / 8)
    regs = []
    n0 = len(first) - 4
    for t in range(count):
        if t == 0:
            row = np.delete(first, cf, axis=0)
        elif t == 1 and len(h) == 4:
            row = first
        else:
            row = np.arange(width).reshape(-1, 4)
        reserved = set()
        for i in range(3):
            if t == (i if phich >= 4 else 0):
                reserved.update(
                    (pci * len(row) // n0 + m + i * len(row) // 3) % len(row) for m in range(groups)
                )
        for j, reg in enumerate(row):
            if j not in reserved:
                stride = 6 if t == 0 or (t == 1 and len(h) == 4) else 4
                regs.append((int(reg[0]) // stride * stride, t, reg + t * width))
    cells = np.array([r for _, _, r in sorted(regs)])
    order = np.roll(permutation(len(cells)), -pci)
    data = np.empty((len(cells), 8))
    data[order] = soft(grid, h, cells.ravel()).reshape(-1, 8)
    return count, data.ravel() * signs(5 * 512 + pci, data.size)


def grant(llr, blocks, tdd=False):
    """TS 36.213 §9.1.1 common search space, TS 36.212 §5.3.3.1.3 format 1A."""
    riv_bits = (blocks * (blocks + 1) // 2 - 1).bit_length()
    length = riv_bits + 15 + 3 * tdd
    length += length in (12, 14, 16, 20, 24, 26, 32, 40, 44, 56)
    rv_at = 9 + tdd
    for size in (4 * 72, 8 * 72):
        for start in range(0, min(16 * 72, len(llr)) - size + 1, size):
            word = convolution(llr[start : start + size], length + 16)
            if word[:2] != "10" or crc(word, 0x11021) != 65535:
                continue
            riv = int(word[2 : 2 + riv_bits], 2)
            run, first = divmod(riv, blocks)
            if first + run + 1 > blocks:
                run, first = blocks - run, blocks - 1 - first
            bits = word[2 + riv_bits :]
            mcs = int(bits[:5], 2)
            if first + run + 1 <= blocks and mcs < 27:
                yield (
                    first,
                    run + 1,
                    TBS[int(bits[rv_at + 3])][mcs],
                    int(bits[rv_at : rv_at + 2], 2),
                )


# TS 36.212 table 5.1.3-3 for the two DCI 1A columns above.
QPP = {
    56: (19, 42),
    80: (11, 20),
    96: (11, 24),
    112: (41, 84),
    128: (15, 32),
    144: (17, 108),
    168: (101, 84),
    200: (13, 50),
    232: (85, 58),
    248: (33, 62),
    280: (103, 210),
    320: (21, 120),
    352: (21, 44),
    400: (151, 40),
    416: (25, 52),
    464: (247, 58),
    480: (89, 180),
    512: (31, 64),
    528: (17, 66),
    576: (65, 96),
    608: (37, 76),
    624: (41, 234),
    656: (185, 82),
    704: (155, 44),
    720: (79, 120),
    768: (217, 48),
    800: (17, 80),
    864: (17, 48),
    928: (15, 58),
    992: (65, 124),
    1024: (31, 64),
    1088: (171, 204),
    1152: (35, 72),
    1184: (19, 74),
    1216: (39, 76),
    1280: (199, 240),
    1312: (21, 82),
    1408: (43, 88),
    1504: (49, 846),
    1632: (25, 102),
    1760: (27, 110),
    1824: (29, 114),
    1888: (45, 354),
    2240: (209, 420),
}


def dematch(data, k, rv):
    """Undo circular selection and sub-block interleaving, TS 36.212 §5.1.4."""
    length = k + 4
    rows = ceil(length / 32)
    size = 32 * rows
    columns = [int(f"{i:05b}"[::-1], 2) for i in range(32)]
    order = np.arange(size).reshape(rows, 32)[:, columns].T.ravel()
    idx = np.arange(3 * length).reshape(3, length)
    padded = np.pad(idx, ((0, 0), (size - length, 0)), constant_values=-1)
    circular = np.r_[
        padded[0, order], np.column_stack((padded[1, order], padded[2, (order + 1) % size])).ravel()
    ]
    rotated = np.roll(circular, -rows * (24 * rv + 2))
    mapping = np.resize(rotated[rotated >= 0], len(data))
    return np.bincount(mapping, weights=data, minlength=3 * length).reshape(3, length)


def constituent(systematic, parity, tail):
    """Max-log-MAP for the terminated eight-state code, TS 36.212 figure 5.1.3-2."""
    sys = np.r_[systematic, tail[::2]]
    checks = np.r_[parity, tail[1::2]]
    state = np.repeat(np.arange(8), 2)
    bit = np.arange(16) % 2
    feedback = bit ^ (state >> 1 & 1) ^ (state >> 2)
    output = feedback ^ (state & 1) ^ (state >> 2)
    dest = (state * 2 + feedback) % 8
    incoming = np.argsort(dest).reshape(8, 2)
    metric = sys[:, None] * (1 - 2 * bit) + checks[:, None] * (1 - 2 * output)
    alpha = np.full((len(sys) + 1, 8), -np.inf)
    alpha[0, 0] = 0
    for i, row in enumerate(metric):
        alpha[i + 1] = (alpha[i, state] + row)[incoming].max(axis=1)
    beta = alpha[0]
    result = np.empty_like(sys)
    for i in reversed(range(len(sys))):
        cost = metric[i] + beta[dest]
        posterior = (alpha[i, state] + cost).reshape(8, 2).max(axis=0)
        result[i] = (posterior[0] - posterior[1]) / 2
        beta = cost.reshape(8, 2).max(axis=1)
    return result[:-3]


def transport(streams):
    k = streams.shape[1] - 4
    f1, f2 = QPP[k]
    i = np.arange(k)
    order = (f1 * i + f2 * i * i) % k
    systematic, first, second = streams[:, :k]
    tail = streams[:, k:].T.ravel()
    prior = np.zeros(k)
    for _ in range(6):
        a = systematic + prior
        b = systematic[order] + 0.75 * (constituent(a, first, tail[:6]) - a)[order]
        posterior = constituent(b, second, tail[6:])
        bits = np.empty(k, int)
        bits[order] = posterior < 0
        if bits.any() and crc(bits, 0x1864CFB) == 0:
            return "".join(map(str, bits[:-24].tolist()))
        prior[order] = 0.75 * (posterior - b)
    return None


def fields(bits):
    """TS 36.331 §6.3.1, unaligned PER BCCH-DL-SCH c1/SIB1 root fields."""
    pos = 0

    def take(n):
        nonlocal pos
        pos += n
        if pos > len(bits):
            raise ValueError
        return int(bits[pos - n : pos], 2)

    try:
        if take(2) != 1:
            return None
        power = take(1)
        take(2)
        csg = take(1)
        count = take(3) + 1
        if count > 6:
            return None
        networks = []
        mcc = ""
        for _ in range(count):
            if take(1):
                mcc = "".join(str(take(4)) for _ in range(3))
            digits = 2 + take(1)
            mnc = "".join(str(take(4)) for _ in range(digits))
            if len(mcc) != 3 or len(mnc) != digits:
                return None
            networks.append(mcc + mnc)
            take(1)
        tac = take(16)
        cell = take(28)
        take(3 + 27 * csg)
        offset = take(1)
        take(6 + 3 * offset + 6 * power)
        band = take(6) + 1
    except ValueError:
        return None
    return {"plmn": networks[0], "plmns": networks, "tac": tac, "cell_id": cell, "band": band}


def pdsch(grid, h, pci, count, first, run, tdd=False):
    width = grid.shape[1]
    k = np.arange(width)
    used = np.tile((k >= 12 * first) & (k < 12 * (first + run)), (14, 1))
    used[:count] = False
    used[13 if tdd else slice(5, 7), width // 2 - 36 : width // 2 + 36] = False
    for t in (4, 7, 11):
        used[t, (k - pci - (0 if t == 7 else 3)) % (6 if len(h) == 1 else 3) == 0] = False
    if len(h) == 4:
        for t in (1, 8):
            used[t, (k - pci) % 3 == 0] = False
    data = soft(grid, h, np.flatnonzero(used))
    return data * signs((65535 << 14) + (5 << 9) + pci, len(data))


def sib1(iq, rate, sync, mib):
    index, ports, phich, sfn = mib
    blocks = BLOCKS[index]
    if abs(sync.offset + sync.error) + blocks * 90000 > rate / 2:
        return {"sib1": "recording too narrow for control channel"}
    for frame, grid in enumerate(subframes(iq, rate, sync, blocks, 5)):
        if (sfn + frame) % 2:
            continue
        h = channels(grid, sync.pci, ports, 5)
        # The TDD UL/DL configuration is only known after SIB1. Table 6.9-1
        # allows three PHICH multipliers in subframe five; require both CRCs.
        for mi in (0, 1, 2) if sync.tdd else (1,):
            ctrl = control(grid, h, sync.pci, phich, mi)
            if ctrl is None:
                continue
            count, llr = ctrl
            for first, run, size, rv in grant(llr, blocks, sync.tdd):
                data = pdsch(grid, h, sync.pci, count, first, run, sync.tdd)
                bits = transport(dematch(data, size + 24, rv))
                if bits and (result := fields(bits)):
                    return result
    return {"sib1": "no checked SIB1"}
