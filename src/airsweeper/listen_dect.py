"""Classic DECT fixed-part A-fields from short and active slots.

ETSI EN 300 175-2 specifies the 1.152 Mbaud GFSK P00 short physical packet,
P08 low-capacity and P32 basic packets; EN 300 175-3 clauses 6.2.5, 7.1 and
7.2 specify A-field R-CRC, NT and QT (Fixed Part Capabilities, Extended Fixed
Part Capabilities, Static System Information and Multiframe Number);
EN 300 175-6 clauses 5 and 6 specify RFPI, PARI, Access Rights Classes A to E,
EMC/EIC/POC/FIL, FPN/FPS and RPN. Only clear fixed-part A-field headers are
read. No B-field traffic or voice is ever parsed.
"""

from bisect import bisect_left, bisect_right

import numpy as np
from scipy import ndimage

from airsweeper.channel import _to_rate
from airsweeper.detectors.dect import FRAME, PACKET, RATE, SPS, SYNC, _sync
from airsweeper.framing import crc_check
from airsweeper.listen_noise import label

NAME = "dect"
VERSION = 4
MODES = ("dect",)
_CADENCE_SLACK = 2 * SPS
# The envelope filter adds about five bits to the measured burst length.
_ENVELOPE_BIAS = 4.75
_ENVELOPE_SLACK = 2.0


def _identity(raw: bytes, tail: int) -> dict | None:
    arc = (tail >> 36) & 7
    rfpi = raw[1:6].hex()
    row: dict = {
        "ari_class": "ABCD"[arc] if arc < 4 else "E",
        "arc": arc,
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
        if arc in (1, 2, 3):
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
        elif arc == 3:
            row.update(gop=(tail >> 16) & 0xFFFFF, fpn=(tail >> 8) & 0xFF)
        else:
            # Class E: 16-bit fill pattern, 12-bit fixed part number and RPN.
            fil = (tail >> 20) & 0xFFFF
            row.update(fil=fil, fill_pattern=fil, fpn=(tail >> 8) & 0xFFF, rpn=tail & 0xFF)
    return row


def _qt(tail: int) -> dict | None:
    qh = (tail >> 36) & 0xF
    a8 = (tail >> 32) & 0xFF
    a9 = (tail >> 24) & 0xFF
    a10 = (tail >> 16) & 0xFF
    a11 = (tail >> 8) & 0xFF
    a12 = tail & 0xFF
    row: dict = {"qt_type": qh}
    if qh in (0, 1):
        sn = a8 & 0x0F
        cn = a11 & 0x3F
        pscn = a12 & 0x3F
        carriers = []
        if a9 & 0x02:
            carriers.append(0)
        if a9 & 0x01:
            carriers.append(1)
        for carrier in range(2, 10):
            if a10 & (1 << (9 - carrier)):
                carriers.append(carrier)
        row.update(
            nr=(a8 >> 4) & 1,
            sn=sn,
            slot_number=sn,
            sp=(a9 >> 6) & 3,
            esc=(a9 >> 5) & 1,
            txs=(a9 >> 3) & 3,
            mc=(a9 >> 2) & 1,
            carriers_available=carriers,
            spr1=(a11 >> 6) & 3,
            cn=cn,
            carrier_number=cn,
            spr2=(a12 >> 6) & 3,
            pscn=pscn,
            scan_carrier_number=pscn,
        )
        return row
    if qh == 3:
        physical_mac = (tail >> 16) & 0xFFFFF
        if physical_mac & (1 << 17):  # reserved a14
            return None
        row.update(
            physical_mac_capabilities=physical_mac,
            higher_layer_capabilities=tail & 0xFFFF,
        )
        return row
    if qh == 4:
        encryption = bool((a8 >> 1) & 1)
        rep_capability = bool((a9 >> 6) & 1)
        mac_suspend = bool((a9 >> 2) & 1)
        row.update(
            crfp_hops=(a8 >> 2) & 3,
            crfp_encryption=encryption,
            crfp_enc=encryption,
            rep_hops=((a8 & 1) << 1) | ((a9 >> 7) & 1),
            rep_capability=rep_capability,
            rep_cap=rep_capability,
            sync=(a9 >> 4) & 3,
            a20=bool((a9 >> 3) & 1),
            mac_suspend=mac_suspend,
            mac_susp=mac_suspend,
            mac_ipq=bool((a9 >> 1) & 1),
            a23=bool(a9 & 1),
            higher_layer_capabilities=(a10 << 16) | (a11 << 8) | a12,
        )
        return row
    if qh == 6:
        mfn = tail & 0xFFFFFF
        row.update(
            spare=(tail >> 24) & 0xFFFF,
            multiframe_number=mfn,
            mfn=mfn,
        )
        return row
    return None


def _broadcast(raw: bytes) -> dict | None:
    if not crc_check(raw, 0x0589, 0, xor=1):
        return None
    header = raw[0]
    ta = (header >> 5) & 7
    ba = (header >> 1) & 7
    if ba != 7:  # NT/QT broadcast headers carry no B-field.
        return None
    tail = int.from_bytes(raw[1:6], "big")
    if ta in (2, 3):
        row = _identity(raw, tail)
    elif ta == 4:
        row = _qt(tail)
    else:
        return None
    return None if row is None else {**row, "frame_hex": raw.hex()}


def _packet_kind(samples: int) -> str | None:
    bits = samples / SPS
    if abs(bits - (96 + _ENVELOPE_BIAS)) <= _ENVELOPE_SLACK:
        return "P00"
    if 180 + _ENVELOPE_BIAS - _ENVELOPE_SLACK <= bits <= 320 + _ENVELOPE_BIAS + _ENVELOPE_SLACK:
        return "P08"
    for nominal in (420, 424):
        if abs(bits - (nominal + _ENVELOPE_BIAS)) <= _ENVELOPE_SLACK:
            return "P32"
    return None


def _short_slot_syncs(x):
    # Keep the sweep detector's envelope and sync tests, but collect every
    # short, low-capacity or basic active slot rather than stopping at the first train.
    power = ndimage.uniform_filter1d(abs(x) ** 2, 8 * SPS)
    floor = max(float(np.median(power)), 1e-15)
    peak = ndimage.maximum_filter1d(power, 2 * PACKET)
    active = power > np.maximum(3 * floor, floor + 0.2 * (peak - floor))
    starts = {}
    for left, right in np.flatnonzero(np.diff(active, prepend=False, append=False)).reshape(-1, 2):
        kind = _packet_kind(int(right - left))
        if kind is not None and (start := _sync(x, left)) is not None:
            starts.setdefault(start, kind)
    return sorted(starts.items())


def _cadenced(entries):
    # Every qualifying burst is the middle or an end of a three-frame run.
    # Search only a narrow time range either side of each possible middle.
    kinds = dict(entries)
    starts = sorted(kinds)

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
    return [(start, kinds[start]) for start in sorted(confirmed)]


def _decode_burst(x, start: int, kind: str) -> dict | None:
    prefix = len(SYNC)
    index = start + SPS * np.arange(prefix + 8)
    phase = np.angle(x[index + SPS - 1] * x[index].conj())
    bias = phase[:prefix].mean()
    bits = phase > bias
    if np.count_nonzero(bits[:prefix] != (SYNC > 0)) > 2:
        return None
    head = np.packbits(bits[prefix:]).tobytes()
    index = np.arange(start + (prefix + 8) * SPS, start + PACKET, SPS)
    tail = np.angle(x[index + SPS - 1] * x[index].conj()) > bias
    return _broadcast(head + np.packbits(tail).tobytes())


def read(iq, rate, mode, context=None):
    """Read checked fixed-part A-field identities, capabilities and system information."""
    if mode not in MODES or rate < 2_304_000:
        raise ValueError("expected classic DECT at 2.304 MS/s or more")
    x = _to_rate(np.asarray(iq, dtype=np.complex64), rate, RATE)
    # Sync, the fixed A-field structure and its R-CRC are counted as 44
    # effective check bits, with one trial per symbol phase and frame slot.
    certainty = label(
        context,
        seconds=len(x) / RATE,
        bits=44.0,
        trials_per_second=4_608_000.0,
    )
    step = 10 * FRAME
    pad = 2 * FRAME + 5 * PACKET
    last = -PACKET
    for owned in range(0, len(x), step):
        left = max(0, owned - pad)
        stop = min(len(x), owned + step + pad)
        if stop - left < 2 * (FRAME - _CADENCE_SLACK) + PACKET:
            continue
        view = x[left:stop]
        for at, kind in _cadenced(_short_slot_syncs(view)):
            start = left + at
            if not (owned <= start < owned + step):
                continue
            if start - last <= _CADENCE_SLACK:
                continue  # A fitted onset may wobble either side of an ownership boundary.
            if (row := _decode_burst(view, at, kind)) is not None:
                last = start
                yield start / RATE, "DECT A-field R-CRC", {"certainty": certainty, **row}
