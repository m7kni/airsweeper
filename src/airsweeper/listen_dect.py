"""Classic DECT P00 fixed-part broadcast A-fields only.

ETSI EN 300 175-3 clauses 6.2.5, 7.1 and 7.2 specify R-CRC, NT and QT;
EN 300 175-6 clause 5 specifies the RFPI. No RFPI export, paging or B-field.
"""

import numpy as np

from airsweeper.channel import _to_rate
from airsweeper.detectors.dect import FRAME, PACKET, RATE, SPS, SYNC, _train
from airsweeper.framing import crc_check

NAME = "dect"
VERSION = 1
MODES = ("dect",)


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


def _starts(x):
    # The detector finds the first train in a cut. Look for later trains and
    # keep two extra frames either side of each owned interval to prove cadence.
    step = 10 * FRAME
    pad = 2 * FRAME + 5 * PACKET
    for owned in range(0, len(x), step):
        left = max(0, owned - pad)
        stop = min(len(x), owned + step + pad)
        while stop - left >= 2 * FRAME + PACKET:
            starts, _ = _train(x[left:stop])
            if not starts:
                break
            yield from (left + at for at in starts if owned <= left + at < owned + step)
            left += starts[-1] + PACKET


def read(iq, rate, mode):
    """Read public fixed-part class, capabilities or multiframe numbering."""
    if mode not in MODES or rate < 2_304_000:
        raise ValueError("expected classic DECT at 2.304 MS/s or more")
    x = _to_rate(np.asarray(iq, dtype=np.complex64), rate, RATE)
    prefix = len(SYNC)
    for start in _starts(x):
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
            yield start / RATE, "DECT A-field R-CRC", {"certainty": "measured", **row}
