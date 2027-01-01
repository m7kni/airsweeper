"""IEEE 802.15.4-2006 2450 MHz O-QPSK (clauses 6.5 and 7.2).

Only classic clear beacons with no pending addresses, GTS descriptors or
opaque payload are accepted. Do not export source addresses or raw frames.
"""

import numpy as np

from airsweeper.channel import _to_rate
from airsweeper.detectors.ieee802154 import HEADER, RATE, SYMBOL, _headers, _turns
from airsweeper.framing import reflected_crc

NAME = "ieee802154"
VERSION = 1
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
    prefix = _octets(iq, at, 3)  # PHR and MAC frame control, not payload
    if prefix is None:
        return None
    control = int.from_bytes(prefix[1:], "little")
    source = control >> 14
    # No security, destination address, IEs or newer frame version. Only a
    # legacy beacon with a source address and the four fixed beacon octets.
    length = prefix[0]
    if control & ~0xD010 or source < 2 or length != (13 if source == 2 else 19):
        return None
    suffix = _octets(iq, at + 6 * SYMBOL, length - 2)
    if suffix is None:
        return None
    options = suffix[-6:-2]
    if options[1] & 0x20 or options[2] & 0x7F or options[3] != 0:
        return None
    frame = prefix[1:] + suffix
    if reflected_crc(frame, 0x8408) != 0:
        return None
    return {
        "certainty": "measured",
        "mac": {
            "frame_control": control,
            "frame_type": "beacon",
            "sequence": suffix[0],
            "source_pan": suffix[1:3][::-1].hex(),
        },
    }


def read(iq, rate, mode):
    """Read checked classic clear beacons on one centred 2.4 GHz channel."""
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
