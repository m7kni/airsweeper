"""Passive GS1 Gen2 PIE Query recognition. See GS1 Gen2 v2, clause 6 and Annex F."""

from dataclasses import dataclass

import numpy as np
from scipy.ndimage import maximum_filter1d, uniform_filter1d


@dataclass(frozen=True, slots=True)
class Query:
    """Timing and public reader command fields from one checked Query."""

    sample: int
    tari_us: float
    dr: str
    m: int
    q: int


def queries(iq, fs):
    """Return only timing of valid Queries on one channel sampled at >=2 MS/s."""
    return [(sample, tari) for sample, tari, _ in _checked_queries(iq, fs)]


def query_details(iq, fs) -> list[Query]:
    """Read checked Query commands, without any tag responses or identities."""
    return [
        Query(
            sample,
            tari,
            "64/3" if bits[4] else "8",
            1 << (2 * int(bits[5]) + int(bits[6])),
            sum(int(bit) << i for i, bit in enumerate(bits[13:17][::-1])),
        )
        for sample, tari, bits in _checked_queries(iq, fs)
    ]


def _checked_queries(iq, fs):
    if fs < 2e6:
        raise ValueError("need at least 2 MS/s")
    us = fs / 1e6
    if len(iq) < 150 * us:
        return
    # DSB, SSB and phase reversal ASK share the same pulse interval envelope.
    env = uniform_filter1d(np.abs(iq), max(1, round(0.8 * us)))
    high = env > 0.49 * maximum_filter1d(env, round(128 * us))
    edges = np.diff(high.astype(np.int8))
    rise = np.flatnonzero(edges == 1) + 1
    fall = np.flatnonzero(edges == -1) + 1
    if len(rise) < 26 or not len(fall):
        return
    if rise[0] < fall[0]:
        rise = rise[1:]
    low = (rise - fall[: len(rise)]) / us
    window = np.flatnonzero((low >= 10.5) & (low <= 14.5))
    p = np.diff(rise) / us
    for i in window:
        if i + 25 >= len(rise):
            break
        t, rt, tr = p[i : i + 3]
        if not (5.5 <= t <= 26 and 2.3 * t <= rt <= 3.2 * t and 1.04 * rt <= tr <= 3.1 * rt):
            continue
        data = p[i + 3 : i + 25]
        bits = data > rt / 2
        if not bits[0] or bits[1:4].any():
            continue
        if np.any(abs(data - np.where(bits, rt - t, t)) > max(1.5, 0.2 * t)):
            continue
        widths = low[i + 1 : i + 26]
        if np.ptp(widths) > max(2, 0.30 * t):
            continue
        reg = 9
        for bit in bits:
            reg = ((reg << 1) & 31) ^ (9 if (reg >> 4) ^ int(bit) else 0)
        if not reg:
            yield int(fall[i]), float(t), bits
