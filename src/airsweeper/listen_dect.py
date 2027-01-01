"""Classic DECT P00 fixed-part broadcast A-fields only.

ETSI EN 300 175-2 specifies the 1.152 Mbaud GFSK P00 short physical packet;
EN 300 175-3 clauses 6.2.5, 7.1 and 7.2 specify A-field R-CRC, NT and QT
(Fixed Part Capabilities and Multiframe Number); EN 300 175-6 clauses 5 and 6
specify RFPI, PARI, Access Rights Classes A to D, EMC/EIC/POC, FPN/FPS and RPN.
No B-field traffic or voice is ever read.

Checked A-fields stay measured without a recording-level noise bound.
"""

from bisect import bisect_left, bisect_right

import numpy as np
from scipy import ndimage

from airsweeper.channel import _to_rate
from airsweeper.detectors.dect import FRAME, PACKET, RATE, SPS, SYNC, _sync
from airsweeper.framing import crc_check

NAME = "dect"
VERSION = 2
MODES = ("dect",)
_CADENCE_SLACK = 2 * SPS


def _identity(raw: bytes, tail: int) -> dict | None:
    arc = (tail >> 36) & 7
    if arc > 3:  # Class E covers portable-to-portable calls, not fixed parts.
        return None
    rfpi = raw[1:6].hex()
    row: dict = {
        "ari_class": "ABCD"[arc],
        "rfpi": rfpi,
        "sari_available": bool((tail >> 39) & 1),
        "parties": [{"scheme": "dect-rfpi", "role": "sender", "value": rfpi}],
    }
    if arc == 0:
        emc, fpn, rpn = (tail >> 20) & 0xFFFF, (tail >> 3) & 0x1FFFF, tail & 0x7
        if not emc or not fpn:
            return None
        pari = (tail >> 3) & 0xFFFFFFFFF
        row.update(pari=f"{pari:09x}", emc=emc, fpn=fpn, rpn=rpn)
    else:
        pari = (tail >> 8) & 0x7FFFFFFF
        row.update(pari=f"{pari:08x}", rpn=tail & 0xFF)
        if arc == 1:
            eic, fpn, fps = (tail >> 20) & 0xFFFF, (tail >> 12) & 0xFF, (tail >> 8) & 0xF
            if not eic:
                return None
            row.update(eic=eic, fpn=fpn, fps=fps)
        elif arc == 2:
            poc, fpn, fps = (tail >> 20) & 0xFFFF, (tail >> 12) & 0xFF, (tail >> 8) & 0xF
            if not poc:
                return None
            row.update(poc=poc, fpn=fpn, fps=fps)
    return row


def _broadcast(raw: bytes) -> dict | None:
    if not crc_check(raw, 0x0589, 0, xor=1):
        return None
    tail = int.from_bytes(raw[1:6], "big")
    if raw[0] == 0x6E:
        row = _identity(raw, tail)
        return None if row is None else {**row, "frame_hex": raw.hex()}
    if tail >> 36 == 3:
        physical_mac = (tail >> 16) & 0xFFFFF
        if physical_mac & (1 << 17):  # reserved a14
            return None
        return {
            "physical_mac_capabilities": physical_mac,
            "higher_layer_capabilities": tail & 0xFFFF,
            "frame_hex": raw.hex(),
        }
    if tail >> 24 == 0x6F0F:
        return {"multiframe_number": tail & 0xFFFFFF, "frame_hex": raw.hex()}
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


def _decode_burst(x, start: int) -> dict | None:
    prefix = len(SYNC)
    index = start + SPS * np.arange(prefix + 8)
    phase = np.angle(x[index + SPS - 1] * x[index].conj())
    bias = phase[:prefix].mean()
    bits = phase > bias
    if np.count_nonzero(bits[:prefix] != (SYNC > 0)) > 2:
        return None
    head = np.packbits(bits[prefix:]).tobytes()
    if head not in (b"\x6e", b"\x8e"):  # NT/QT with no B-field on a classic short slot
        return None
    index = np.arange(start + (prefix + 8) * SPS, start + PACKET, SPS)
    tail = np.angle(x[index + SPS - 1] * x[index].conj()) > bias
    return _broadcast(head + np.packbits(tail).tobytes())


def read(iq, rate, mode):
    """Read checked fixed-part A-field identities, capabilities and multiframe timing."""
    if mode not in MODES or rate < 2_304_000:
        raise ValueError("expected classic DECT at 2.304 MS/s or more")
    x = _to_rate(np.asarray(iq, dtype=np.complex64), rate, RATE)
    step = 10 * FRAME
    pad = 2 * FRAME + 5 * PACKET
    last = -PACKET
    for owned in range(0, len(x), step):
        left = max(0, owned - pad)
        stop = min(len(x), owned + step + pad)
        if stop - left < 2 * (FRAME - _CADENCE_SLACK) + PACKET:
            continue
        view = x[left:stop]
        for at in _cadenced(_short_slot_syncs(view)):
            start = left + at
            if not (owned <= start < owned + step):
                continue
            if start - last <= _CADENCE_SLACK:
                continue  # A fitted onset may wobble either side of an ownership boundary.
            if (row := _decode_burst(view, at)) is not None:
                last = start
                yield start / RATE, "DECT A-field R-CRC", {"certainty": "measured", **row}
