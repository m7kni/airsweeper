"""Offline FR1 Case A SSBs below 3 GHz, TS 38.211 §§7.3.3, 7.4.1 and 7.4.3."""

from functools import cache

import numpy as np
from scipy import fft

from airsweeper.listen_nr_broadcast import INFORMATION, INPUT, SUBBLOCK, _gold, _nr_primary


@cache
def secondary(sector):
    """TS 38.211 §7.4.2, 336 groups for each primary sequence."""
    a = [1, 0, 0, 0, 0, 0, 0]
    b = a.copy()
    for _ in range(120):
        a.append(a[-7] ^ a[-3])
        b.append(b[-7] ^ b[-6])
    a, b = 1 - 2 * np.array(a), 1 - 2 * np.array(b)
    return np.array(
        [np.roll(a, -15 * (g // 112) - 5 * sector) * np.roll(b, -(g % 112)) for g in range(336)]
    )


def _timing_peaks(power):
    """Take up to four PSS peaks, suppressing one 18-sample prefix either side."""
    peaks = []
    # This correlation row is scratch space. Nearby samples of one strong
    # arrival must not use up the budget for cells with other timings.
    for _ in range(4):
        peak = int(power.argmax())
        if not power[peak]:
            break
        peaks.append(peak)
        power[max(0, peak - 18) : peak + 19] = 0
    return np.asarray(peaks, dtype=int)


def _window_syncs(iq, rate, centre, refs):
    """Find paired sync sequences on the TS 38.104 §5.4.3 global raster."""
    n = 256
    length = refs.shape[1]
    spec = fft.fft(iq)
    idx = np.arange(length) - length // 2
    for j in range(
        max(1, (centre - rate // 2) // 1200000), min(2500, (centre + rate // 2) // 1200000 + 1)
    ):
        for m in [1, 3, 5]:
            freq = j * 1200000 + m * 50000
            offset = freq - centre
            if abs(offset) > rate // 2 - 1800000:
                continue
            sub = np.roll(spec[(idx + offset // 50) % len(spec)], length // 2)
            y = fft.ifft(sub)
            corr = abs(fft.ifft(refs * sub)) ** 2
            for k, row in enumerate(corr):
                # The three remaining SSB symbols must fit in this same window.
                valid = row[: length - (3 * 274 + n) + 1]
                t = _timing_peaks(valid)
                if not t.size:
                    continue
                grid = fft.fft(y[t[:, None, None] + np.array([0, 548])[:, None] + np.arange(n)])[
                    :, :, np.arange(-64, 63)
                ]
                z = grid[:, 0].conj() * grid[:, 1] * _nr_primary()[k]
                score = abs(z @ secondary(k).T) / (
                    np.linalg.norm(z, axis=1)[:, None] * np.sqrt(127) + 1e-12
                )
                for peak, scores in zip(t, score, strict=True):
                    group = int(scores.argmax())
                    if scores[group] > 0.45:
                        yield freq, group * 3 + k, int(peak), y


def polar(llr, info):
    """Successive cancellation with frozen zeros, TS 38.212 §5.3.1."""
    frozen = np.ones(len(llr), bool)
    frozen[info] = False
    bits = np.zeros(len(llr), np.int8)

    def visit(values, start):
        if len(values) == 1:
            bits[start] = not frozen[start] and values[0] < 0
            return bits[start : start + 1]
        a, b = np.split(values, 2)
        left = visit(np.sign(a) * np.sign(b) * np.minimum(abs(a), abs(b)), start)
        right = visit(b + (1 - 2 * left) * a, start + len(a))
        return np.r_[left ^ right, right]

    visit(llr, 0)
    return bits[info]


def pbch(llr, pci):
    """Check CRC24C before unpacking the payload, TS 38.212 §7.1 and TS 38.331 MIB."""
    soft = np.empty(512)
    soft.reshape(32, 16)[SUBBLOCK] = np.bincount(np.arange(864) % 512, weights=llr).reshape(32, 16)
    word = np.empty(56, np.int8)
    word[INPUT] = polar(soft, INFORMATION)
    remainder = 0
    for bit in word:
        remainder = (remainder << 1) | int(bit)
        if remainder >= 1 << 24:
            remainder ^= 0x1B2B117
    if remainder or not word.any():
        return None
    pattern = [
        16,
        23,
        18,
        17,
        8,
        30,
        10,
        6,
        24,
        7,
        0,
        5,
        3,
        2,
        1,
        4,
        9,
        11,
        12,
        13,
        14,
        15,
        19,
        20,
        21,
        22,
        25,
        26,
        27,
        28,
        29,
        31,
    ]
    selector = 2 * int(word[6]) + int(word[24])
    word[np.delete(np.arange(32), [0, 6, 24])] ^= _gold(pci, 116).reshape(4, 29)[selector]
    payload = "".join(map(str, word[pattern].tolist()))
    if payload[14] != "0" or payload[-1] != "0":
        return None
    return (
        {
            "common_scs_hz": 15000 << int(payload[15]),
            "k_ssb": int(payload[11] + payload[16:20], 2),
            "dmrs_type_a_position": 2 + int(payload[20]),
            "coreset_zero": int(payload[21:25], 2),
            "search_space_zero": int(payload[25:29], 2),
        },
        int(payload[:10], 2),
        int(payload[10]),
    )


def broadcast(y, t, pci):
    grid = fft.fft(y[t + 274 * np.arange(1, 4)[:, None] + np.arange(256)])[:, np.arange(-120, 120)]
    used = np.ones((3, 240), bool)
    used[1, 48:192] = False
    pilots = used & (np.arange(240) % 4 == pci % 4)
    for beam in range(8):
        seed = (beam + 1) * (2048 * (pci // 4 + 1) + 64) + pci % 4
        q = 1 - 2 * _gold(seed, 288)
        estimates = grid[pilots] * (q[::2] - 1j * q[1::2])
        if abs(np.vdot(estimates[:-1], estimates[1:])) < 0.45 * np.vdot(estimates, estimates).real:
            continue
        h = np.empty_like(grid)
        h[pilots] = estimates
        for r in range(3):
            h[r] = np.interp(np.arange(240), np.flatnonzero(pilots[r]), h[r, pilots[r]])
        data = (grid * h.conj())[used & ~pilots]
        llr = np.column_stack((data.real, data.imag)).ravel() * (
            1 - 2 * _gold(pci, 3456).reshape(4, 864)[beam % 4]
        )
        result = pbch(llr, pci)
        if result and result[2] == beam // 4:
            return result, beam % 4
    return None


def checked_blocks(iq, rate, centre):
    """Return the first checked block per raster frequency and PCI, timed at 3.84 MS/s."""
    refs = fft.fft(
        fft.ifft(
            np.fft.ifftshift(np.pad(np.array(_nr_primary()), ((0, 0), (64, 65))), axes=1)
        ).astype("F"),
        76800,
    ).conj()
    size = rate // 50
    # A millisecond of overlap covers a four-symbol block across a window edge.
    # Anchor the final window to the end even for a partial last millisecond.
    step = size - rate // 1000
    seen = set()
    last = len(iq) - size
    for offset in range(0, last + step, step):
        start = min(offset, last)
        for freq, pci, t, y in _window_syncs(iq[start : start + size], rate, centre, refs):
            if (freq, pci) in seen:
                continue
            result = broadcast(y, t, pci)
            if result:
                seen.add((freq, pci))
                mib, beam = result
                yield freq, pci, round(start * 3840000 / rate) + t, mib, beam
