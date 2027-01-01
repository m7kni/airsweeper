"""IEEE 802.15.4-2006 / 802.15.4-2015 2450 MHz O-QPSK (clauses 6.5, 7.2, 9).

Demodulates 32-chip DSSS symbols, verifies the IEEE 802.15.4 CRC-16 FCS and
parses clear MAC headers and short/EUI-64 addresses via ``listen_sun.header``.
When the MAC security-enabled bit (bit 3) is set, the clear MAC and auxiliary
security header fields are kept while the encrypted payload and MIC stay unread
and out of ``frame_hex``.

Recording-level false-positive bound (circularly symmetric white noise):
- The 10 disjoint synchronisation header (SHR) symbols (eight zero symbols and
  SFD 0xA7) each allow at most 3 turn mismatches out of 31. The 16 even-indexed
  turns in each symbol use disjoint sample pairs, so their signs are exact
  i.i.d. Bernoulli(1/2): p_sym <= sum_{k=0..3} comb(16, k) / 2^16 = 697 / 65536,
  giving p_SHR <= (697 / 65536)^10 = 1.85e-20.
- The 4 disjoint FCS symbols are fixed by CRC-16 of the preceding MAC octets
  and each allows at most 6 turn mismatches out of 31 (hence <= 6 among its 16
  disjoint even turns): p_FCS <= (14893 / 65536)^4 = 2.67e-3.
- Across all 16 channels at 4 MS/s (both chip phases) with up to 3x window
  overlap, the union bound over a 24-hour recording (1.66e13 starting samples)
  is at most 8.2e-10 (< 1e-6), so checked frames claim ``decoded``.
"""

import math

import numpy as np

from airsweeper import listen_sun
from airsweeper.channel import _to_rate
from airsweeper.detectors.ieee802154 import HEADER, RATE, SYMBOL, _headers, _turns
from airsweeper.framing import reflected_crc

NAME = "ieee802154"
VERSION = 2
MODES = ("ieee802154",)
_CHANNELS = 16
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


def recording_false_positive_bound(seconds: float = 86_400.0) -> float:
    """Upper bound on false passes in noise across all 16 2.4 GHz channels."""
    positions = _CHANNELS * 3 * RATE * seconds
    p_shr_sym = sum(math.comb(16, k) for k in range(4)) / 65_536
    p_fcs_sym = sum(math.comb(16, k) for k in range(7)) / 65_536
    return positions * (p_shr_sym**10) * (p_fcs_sym**4)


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
    row: dict = {"certainty": "decoded", **parsed}
    if not row.get("parties"):
        row.pop("parties", None)
    if row["mac"]["frame_control"] & 8:
        # Security-enabled frame: leave encrypted payload and MIC unread.
        row.pop("frame_hex", None)
    else:
        row["frame_hex"] = frame.hex()
    return row


def read(iq, rate, mode):
    """Read checked 2.4 GHz IEEE 802.15.4 frames on one centred channel."""
    if mode not in MODES or rate < 2_000_000:
        raise ValueError("expected IEEE 802.15.4 O-QPSK at 2 MS/s or more")
    x = _to_rate(np.asarray(iq, dtype=np.complex64), rate, RATE)
    last = -SYMBOL
    for at in sorted(_headers(x)):
        if at <= last + 2:
            continue
        row = _frame(x, at)
        if row is not None:
            last = at
            yield at / RATE, "IEEE 802.15.4 FCS", row
