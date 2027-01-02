"""IEEE 802.15.4-2006 / 802.15.4-2015 2450 MHz O-QPSK (clauses 6.5, 7.2, 9).

Demodulates 32-chip DSSS symbols, verifies the IEEE 802.15.4 CRC-16 FCS and
parses MAC headers, beacons, Wi-SUN IEs and clear Zigbee NWK/APS fields via
``listen_sun.header``. Security levels without encryption (MIC-only, bit 2
clear) keep ``frame_hex``; encrypted payloads stay unread and withheld.
A recording-level noise bound promotes a verified frame to decoded only when
the whole recording's false-pass probability stays below one in a million.
"""

import numpy as np

from airsweeper import listen_sun
from airsweeper.channel import _to_rate
from airsweeper.detectors.ieee802154 import HEADER, RATE, SYMBOL, _headers, _turns
from airsweeper.framing import reflected_crc
from airsweeper.listen_noise import label

NAME = "ieee802154"
VERSION = 3
MODES = ("ieee802154",)
_PREAMBLE = [0] * 8 + [7, 10]
# Table 24: symbol 0's chip sequence, cyclically shifted by four chips per
# symbol; symbols 8 to 15 additionally invert odd-numbered chips.
_ZERO = 0xD9C3522E
_CODES = np.stack(
    [
        _turns(((_ZERO >> k) | (_ZERO << (32 - k) & 0xFFFFFFFF)) ^ invert)
        for invert in (0, 0x55555555)
        for k in range(0, 32, 4)
    ]
)


def _symbols(iq):
    chips = iq[::2]
    groups = chips[: len(chips) // 32 * 32].reshape(-1, 32)
    return (groups[:, 1:] * groups[:, :-1].conj()).imag


def _octets(iq, at, count):
    turns = _symbols(iq[at : at + 2 * count * SYMBOL])
    if len(turns) != 2 * count:
        return None
    symbols = (turns @ _CODES.T).argmax(axis=1)
    if np.any(np.sum(turns * _CODES[symbols] <= 0, axis=1) > 6):
        return None
    return (symbols[::2] + 16 * symbols[1::2]).astype(np.uint8).tobytes()


def _frame(iq, at):
    sync = _symbols(iq[at : at + HEADER])
    if np.any(np.sum(sync * _CODES[_PREAMBLE] <= 0, axis=1) > 3):
        return None
    at += HEADER
    phr = _octets(iq, at, 1)
    if phr is None:
        return None
    length = phr[0]
    if not 5 <= length <= 127:
        return None
    frame = _octets(iq, at + 2 * SYMBOL, length)
    if frame is None or reflected_crc(frame, 0x8408) != 0:
        return None
    parsed = listen_sun.header(frame)
    if not parsed:
        return None
    row: dict = {"certainty": "measured", **parsed}
    if not row.get("parties"):
        row.pop("parties", None)
    if row["mac"]["frame_control"] & 8 and (row["mac"].get("security_level") or 0) & 4:
        # Keep the clear header, not the encrypted payload or MIC.
        row.pop("frame_hex", None)
    elif "frame_hex" in row:
        # The MAC reader returns bytes without FCS; this reader saw the FCS.
        row["frame_hex"] = frame.hex()
    return row


def read(iq, rate, mode, context=None):
    """Read checked 2.4 GHz IEEE 802.15.4 frames on one centred channel."""
    if mode not in MODES or rate < 2_000_000:
        raise ValueError("expected IEEE 802.15.4 O-QPSK at 2 MS/s or more")
    x = _to_rate(np.asarray(iq, dtype=np.complex64), rate, RATE)
    # Synchronisation, PHR and the 16-bit FCS are counted conservatively as
    # 48 effective check bits; charge every sample phase over the recording.
    certainty = label(
        context,
        seconds=len(x) / RATE,
        bits=48.0,
        trials_per_second=8_000_000.0,
    )
    last = -SYMBOL
    for at in sorted(_headers(x)):
        if at <= last + 2:
            continue
        row = _frame(x, at)
        if row is not None:
            last = at
            secured = (row.get("mac", {}).get("security_level") or 0) & 4
            if not (row.get("encrypted") or row.get("protected") or secured):
                row["certainty"] = certainty
            yield at / RATE, "IEEE 802.15.4 FCS", row
