"""Offline FR1 Case A and C SSBs, TS 38.211 §§7.3.3, 7.4.1 and 7.4.3."""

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


def _raster(lo, hi):
    """TS 38.104 clause 5.4.3, global synchronisation raster in FR1."""
    for n in range(max(1, lo // 1200000), min(2500, hi // 1200000 + 1)):
        for m in (1, 3, 5):
            if lo <= (freq := 1200000 * n + 50000 * m) <= hi:
                yield freq
    origin, step = 3000000000, 1440000
    first = max(0, (lo - origin + step - 1) // step)
    last = (min(hi, 7125000000) - origin) // step
    for n in range(first, last + 1):
        yield origin + step * n


def _window_syncs(iq, rate, centre, spacing):
    """Find paired sync sequences on the TS 38.104 §5.4.3 global raster."""
    n = 256
    refs = _refs(spacing)
    length = refs.shape[1]
    edge = rate // 2 - 120 * spacing
    spec = fft.fft(iq)
    idx = np.arange(length) - length // 2
    for freq in _raster(centre - edge, centre + edge):
        sub = np.roll(spec[(idx + (freq - centre) // 50) % len(spec)], length // 2)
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


def broadcast(y, t, pci, limits):
    grid = fft.fft(y[t + 274 * np.arange(1, 4)[:, None] + np.arange(256)])[:, np.arange(-120, 120)]
    used = np.ones((3, 240), bool)
    used[1, 48:192] = False
    pilots = used & (np.arange(240) % 4 == pci % 4)
    for dmrs_index in range(8):
        seed = (dmrs_index + 1) * (2048 * (pci // 4 + 1) + 64) + pci % 4
        q = 1 - 2 * _gold(seed, 288)
        estimates = grid[pilots] * (q[::2] - 1j * q[1::2])
        if abs(np.vdot(estimates[:-1], estimates[1:])) < 0.45 * np.vdot(estimates, estimates).real:
            continue
        h = np.empty_like(grid)
        h[pilots] = estimates
        for r in range(3):
            h[r] = np.interp(np.arange(240), np.flatnonzero(pilots[r]), h[r, pilots[r]])
        data = (grid * h.conj())[used & ~pilots]
        llr = np.column_stack((data.real, data.imag)).ravel()
        # TS 38.211 PBCH: for Lmax=4 the DM-RS index includes the half-frame
        # bit, but the scrambling index does not. Lmax=8 uses all three bits.
        for lmax in limits:
            beam = dmrs_index % lmax
            start = beam * 864
            result = pbch(llr * (1 - 2 * _gold(pci, start + 864)[start:]), pci)
            if result and (lmax == 8 or result[2] == dmrs_index // 4):
                return result, beam
    return None


@cache
def _refs(spacing):
    bins = np.fft.ifftshift(np.pad(np.array(_nr_primary()), ((0, 0), (64, 65))), axes=1)
    return fft.fft(fft.ifft(bins).astype("F"), 256 * spacing // 50).conj()


def checked_blocks(iq, rate, centre, spacing=15000):
    """Return the first checked block per frequency and PCI, timed at 256 samples/symbol."""
    size = rate // 50
    if rate < 240 * spacing or len(iq) < size:
        return
    # A millisecond of overlap covers a four-symbol block across a window edge.
    step = size - rate // 1000
    seen = set()
    last = len(iq) - size
    for start in range(0, last + step, step):
        start = min(start, last)
        for freq, pci, t, y in _window_syncs(iq[start : start + size], rate, centre, spacing):
            if (freq, pci) in seen:
                continue
            if freq > 3000000000:
                limits = (8,)
            elif spacing == 30000 and freq >= 1880000000:
                # Case C can use Lmax=4 in paired or Lmax=8 in unpaired
                # spectrum here. The PBCH CRC resolves different phases.
                limits = (8, 4)
            else:
                limits = (4,)
            result = broadcast(y, t, pci, limits)
            if result:
                seen.add((freq, pci))
                mib, beam = result
                yield freq, pci, round(start * 256 * spacing / rate) + t, mib, beam
