"""Classic DECT P00 fixed-part broadcast A-fields only.

ETSI EN 300 175-3 clauses 6.2.5, 7.1 and 7.2 specify R-CRC, NT and QT;
EN 300 175-6 clause 5 specifies the RFPI. No paging, bearer data or B-field.
"""

import numpy as np

from airsweeper.channel import _to_rate
from airsweeper.detectors.dect import PACKET, RATE, SPS, SYNC, _train
from airsweeper.framing import crc_check

NAME = "dect"
VERSION = 1
MODES = ("dect",)


def _identity(tail: int) -> dict | None:
    arc = (tail >> 36) & 7
    if arc > 3:  # Class E covers portable-to-portable calls, not fixed parts.
        return None
    rpn_bits = 8 if arc else 3
    pari = (tail & ((1 << 39) - 1)) >> rpn_bits
    rfpi = f"{tail:010x}"
    row = {
        "rfpi": rfpi,
        "pari": f"{pari:08x}" if arc else f"{pari:09x}",
        "ari_class": "ABCD"[arc],
        "rpn": tail & ((1 << rpn_bits) - 1),
        "parties": [{"scheme": "dect-rfpi", "role": "sender", "value": rfpi}],
    }
    if not arc:
        emc, fpn = pari >> 17, pari & 0x1FFFF
        if not emc or not fpn:
            return None
        row.update(emc=emc, fpn=fpn)
    elif arc == 3:
        row["fpn"] = pari & 0xFF
    # Classes B/C combine FPN and FPS with no fixed boundary between them.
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


def read(iq, rate, mode):
    """Read public fixed-part identities, capabilities or multiframe numbering."""
    if mode not in MODES or rate < 2_304_000:
        raise ValueError("expected classic DECT at 2.304 MS/s or more")
    x = _to_rate(np.asarray(iq, dtype=np.complex64), rate, RATE)
    starts, _ = _train(x)
    prefix = len(SYNC)
    for start in starts:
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
            yield start / RATE, "DECT A-field R-CRC", row
