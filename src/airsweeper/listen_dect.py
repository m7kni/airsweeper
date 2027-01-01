"""Classic DECT P00 fixed-part broadcast A-fields only.

ETSI EN 300 175-3 clauses 6.2.5, 7.1 and 7.2 specify R-CRC, NT and QT;
EN 300 175-6 clause 5 specifies the RFPI. No RFPI export, paging or B-field.
"""

from bisect import bisect_left, bisect_right

import numpy as np
from scipy import ndimage

from airsweeper.channel import _to_rate
from airsweeper.detectors.dect import FRAME, PACKET, RATE, SPS, SYNC, _sync
from airsweeper.framing import crc_check

NAME = "dect"
VERSION = 1
MODES = ("dect",)
_CADENCE_SLACK = 2 * SPS


def _identity(tail: int) -> dict | None:
    arc = (tail >> 36) & 7
    if arc > 3:  # Class E covers portable-to-portable calls, not fixed parts.
        return None
    row = {"ari_class": "ABCD"[arc]}
    if not arc:
        emc, fpn = (tail >> 20) & 0xFFFF, (tail >> 3) & 0x1FFFF
        if not emc or not fpn:
            return None
        row["emc"] = emc
    return row


def _broadcast(raw: bytes) -> dict | None:
    if not crc_check(raw, 0x0589, 0, xor=1):
        return None
    tail = int.from_bytes(raw[1:6], "big")
    if raw[0] == 0x6E:
        return _identity(tail)
    if tail >> 36 == 3:
        physical_mac = (tail >> 16) & 0xFFFFF
        if physical_mac & (1 << 17):  # reserved a14
            return None
        return {
            "physical_mac_capabilities": physical_mac,
            "higher_layer_capabilities": tail & 0xFFFF,
        }
    if tail >> 24 == 0x6F0F:
        return {"multiframe_number": tail & 0xFFFFFF}
    return None


def _short_slot_syncs(x):
    # Keep the sweep detector's envelope and sync tests, but collect every
    # short slot rather than stopping at the first proved train.
    power = ndimage.uniform_filter1d(abs(x) ** 2, 8 * SPS)
    floor = max(float(np.median(power)), 1e-15)
    peak = ndimage.maximum_filter1d(power, 2 * PACKET)
    active = power > np.maximum(3 * floor, floor + 0.2 * (peak - floor))
    starts = set()
    for left, right in np.flatnonzero(np.diff(active, prepend=False, append=False)).reshape(-1, 2):
        if abs(right - left - PACKET) <= 16 * SPS and (start := _sync(x, left)) is not None:
            starts.add(start)
    return sorted(starts)


def _cadenced(starts):
    # Every qualifying burst is the middle or an end of a three-frame run.
    # Search only a narrow time range either side of each possible middle.
    def near(at):
        return slice(
            bisect_left(starts, at - _CADENCE_SLACK), bisect_right(starts, at + _CADENCE_SLACK)
        )

    confirmed = set()
    for middle in starts:
        before = near(middle - FRAME)
        after = near(middle + FRAME)
        if before.start < before.stop and after.start < after.stop:
            confirmed.add(middle)
            confirmed.update(starts[before])
            confirmed.update(starts[after])
    return sorted(confirmed)


def _starts(x):
    # Keep two extra frames on either side for cadence, but let only the
    # interval containing the onset emit it.
    step = 10 * FRAME
    pad = 2 * FRAME + 5 * PACKET
    for owned in range(0, len(x), step):
        left = max(0, owned - pad)
        stop = min(len(x), owned + step + pad)
        if stop - left >= 2 * (FRAME - _CADENCE_SLACK) + PACKET:
            yield from (
                left + at
                for at in _cadenced(_short_slot_syncs(x[left:stop]))
                if owned <= left + at < owned + step
            )


def read(iq, rate, mode):
    """Read public fixed-part class, capabilities or multiframe numbering."""
    if mode not in MODES or rate < 2_304_000:
        raise ValueError("expected classic DECT at 2.304 MS/s or more")
    x = _to_rate(np.asarray(iq, dtype=np.complex64), rate, RATE)
    prefix = len(SYNC)
    last = -PACKET
    for start in _starts(x):
        if start - last <= _CADENCE_SLACK:
            continue  # A fitted onset may wobble either side of an ownership boundary.
        index = start + SPS * np.arange(prefix + 8)
        phase = np.angle(x[index + SPS - 1] * x[index].conj())
        bias = phase[:prefix].mean()
        bits = phase > bias
        if np.count_nonzero(bits[:prefix] != (SYNC > 0)) > 2:
            continue
        head = np.packbits(bits[prefix:]).tobytes()
        if head not in (b"\x6e", b"\x8e"):  # NT/QT with no B-field on a classic short slot
            continue
        index = np.arange(start + (prefix + 8) * SPS, start + PACKET, SPS)
        tail = np.angle(x[index + SPS - 1] * x[index].conj()) > bias
        raw = head + np.packbits(tail).tobytes()
        row = _broadcast(raw)
        if row is not None:
            last = start
            yield start / RATE, "DECT A-field R-CRC", {"certainty": "measured", **row}
