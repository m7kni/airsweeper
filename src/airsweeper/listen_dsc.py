"""Private marine digital selective calls, ITU-R M.493-16, Annex 1.

The sweep keeps only the category. Retain the checked symbols here so that a
working channel, position or party never has to be inferred from display text.
Count one complete, phased call with repeated end markers, before field parsing.
"""

from collections.abc import Iterator
from functools import reduce
from operator import xor

import numpy as np
from numpy.typing import NDArray

from airsweeper.detectors import dsc
from airsweeper.detectors.hdlc import Bits, afsk, slices, to_rate

NAME = "listen_dsc"
VERSION = 2
MODES = ("dsc-vhf", "dsc-mf")
COUNTED_MODES = frozenset(MODES)
CHECK = "ITU-R M.493 symbol checks and ECC"
type Event = tuple[float, str, dict]


def _position(values: list[int], mode: str) -> dict:
    # Quadrant, DDMM, DDDMM. All nines means position unavailable.
    if max(values) > 99:
        return {}
    digits = "".join(f"{v:02}" for v in values)
    quadrant = int(digits[0])
    lm, om = int(digits[3:5]), int(digits[8:])
    lat = int(digits[1:3]) + lm / 60
    lon = int(digits[5:8]) + om / 60
    if quadrant > 3 or lm >= 60 or om >= 60 or lat > 90 or lon > 180:
        return {}
    return {
        "position_format": mode,
        "latitude": -lat if quadrant & 2 else lat,
        "longitude": -lon if quadrant & 1 else lon,
    }


def _working(values: list[int]) -> dict:
    if len(values) != 3 or max(values) > 99:
        return {}
    a, b, c = values
    if a == 90:
        return {"channel": b * 100 + c}
    if a < 30 and any(values):
        return {"frequency_hz": 100 * (a * 10000 + b * 100 + c)}
    return {}


def _fields(frame: bytes, mode: str) -> dict | None:
    message = list(frame[:-1])
    # The detector validates format, category and decimal address symbols.
    call = dsc.parse(message)
    if not call:
        return None
    fmt = message[0]
    start = 1 if fmt == 112 else 2 if fmt == 116 else 7
    sender = message[start : start + 5]
    if sender[-1] % 10 or not any(sender):
        return None
    parties = [{"role": "sender", "scheme": "mmsi", "value": dsc.number(sender)}]
    if fmt in (114, 120, 123):
        destination = message[1:6]
        if destination[-1] % 10 or not any(destination):
            return None
        parties.append(
            {
                "role": "group" if fmt == 114 else "receiver",
                "scheme": "mmsi",
                "value": dsc.number(destination),
            }
        )
    item: dict = {
        "type": "dsc",
        "variant": call.kind,
        "category": call.category,
        "parties": parties,
        "end_of_sequence": message[-1],
        "frame_hex": frame.hex(),
        "layout": "M.493 format through ECC, one octet per seven-bit symbol",
    }
    body = message[start + 5 : -1]
    if fmt == 112:
        if len(body) != 9 or message[-1] != 127:
            return None
        item.update(distress_nature=body[0], subsequent_communication=body[8])
        item.update(_position(body[1:6], mode))
        hour, minute = body[6:8]
        if hour < 24 and minute < 60:
            item["position_utc"] = f"{hour:02}{minute:02}"
    elif len(body) >= 2:
        item["telecommands"] = body[:2]
        # Do not read a distress relay or telephone number as a frequency.
        if (
            fmt != 123
            and call.category != "distress"
            and len(body) == 8
            and body[0] in (100, 101, 109, 113)
        ):
            for name, values in (("working_rx", body[2:5]), ("working_tx", body[5:])):
                if working := _working(values):
                    item[name] = working
    else:
        return None
    return item


def _decision(found: NDArray[np.int16], start: int) -> bytes | None:
    """None for an incomplete call, empty bytes for a failed complete one.

    DX characters occupy alternate slots. The time-diversity copy appears five
    slots later. Two more DX end characters fill the gap to the final RX ECC.
    Look for that trailer even if an earlier pair of copies was unreadable.
    """
    values = []
    for index in range(dsc.LONGEST - 1):
        at = start + 20 * index
        if at + 70 >= found.size:
            return None
        first, second = int(found[at]), int(found[at + 50])
        copies = {first, second} - {-1}
        if index >= 8:
            trailer = (first, second, int(found[at + 40]), int(found[at + 60]))
            for end in dsc.ENDS:
                if trailer.count(end) >= 3:
                    check = {int(found[at + 20]), int(found[at + 70])} - {-1}
                    if copies != {end} or -1 in values or values[0] != values[1] or len(check) != 1:
                        return b""
                    message = [*values[1:], end]
                    ecc = check.pop()
                    return bytes([*message, ecc]) if reduce(xor, message) == ecc else b""
        values.append(copies.pop() if len(copies) == 1 else -1)
    return None


def _streams(iq: np.ndarray, rate: int, baud: int) -> Iterator[Bits]:
    if baud == 1200:
        hz = np.angle(iq[1:] * iq[:-1].conj()) * (rate / (2 * np.pi))
        yield from afsk(
            np.clip(hz, -8000, 8000),
            rate,
            baud,
            [(0, len(hz))],
            tones_hz=(1300, 2100),
            min_rate=8000,
        )
        return
    base = to_rate(iq, rate, 1000)
    turn = np.exp(2j * np.pi * 85 / 1000 * np.arange(len(base)))
    kernel = np.full(10, 0.1)
    low = np.abs(np.convolve(base * turn, kernel, mode="same"))
    high = np.abs(np.convolve(base * turn.conj(), kernel, mode="same"))
    for bits in slices((low - high).astype(np.float32), [], 10.0):
        yield bits
        yield 1 - bits


def _candidates(iq: np.ndarray, rate: int, baud: int) -> Iterator[tuple[int, bytes]]:
    for bits in _streams(iq, rate, baud):
        if len(bits) < 360:
            continue
        found = dsc.symbols(bits)
        for at in np.flatnonzero(dsc.phased(found) >= dsc.NEEDED).tolist():
            # DX alone repeats every 20 bits. Require two of the descending RX
            # phasing characters so shifted DX matches are not extra attempts.
            if sum(found[at + 10 * k] == dsc.PHASING[k] for k in range(1, 16, 2)) < 2:
                continue
            frame = _decision(found, at + 120)
            if frame is not None:
                yield at, frame


def read_counted(
    iq: np.ndarray, rate: int, mode: str, *, owned: tuple[int, int] | None = None
) -> tuple[list[Event], tuple[int, int]]:
    """Read one tuned channel, returning events and (passed, failed) frame totals.

    Ownership is by first phasing bit in the half-open input sample range.
    Three matching end markers and room for the last check copy delimit a
    decision. An erased redundant copy is recoverable, conflicting copies are
    not. A valid ECC still counts if the report layout cannot be interpreted.
    """
    if mode not in MODES or iq.ndim != 1 or rate < (12000 if mode == "dsc-vhf" else 1000):
        raise ValueError("expected one DSC channel at 12 kS/s (VHF) or 1 kS/s (MF) or more")
    baud = 1200 if mode == "dsc-vhf" else 100
    left, right = owned or (0, len(iq))
    # Ten seconds of lookahead covers even 40 pairs at 100 baud. Resolve
    # adjacent timing trials and both windows before assigning a verdict.
    trials: dict[int, set[bytes]] = {}
    for start in range(0, len(iq), 16 * rate):
        block = iq[start : start + 26 * rate]
        if len(block) * baud < 360 * rate:
            break
        for bit, frame in _candidates(block, rate, baud):
            trials.setdefault(start // rate * baud + bit, set()).add(frame)
    events = []
    passed = failed = 0
    for bit in sorted(trials):
        if bit not in trials:
            continue
        alternatives = trials.pop(bit)
        for nearby in (bit + 1, bit + 2):
            alternatives.update(trials.pop(nearby, ()))
        alternatives.discard(b"")
        delay = bit / baud
        if not left <= round(delay * rate) < right:
            continue
        if len(alternatives) != 1:
            failed += 1
            continue
        passed += 1
        if item := _fields(alternatives.pop(), mode):
            events.append((delay, CHECK, item))
    return events, (passed, failed)


def read(iq: np.ndarray, rate: int, mode: str) -> Iterator[Event]:
    """Yield checked private events at the onset of phasing, in seconds."""
    yield from read_counted(iq, rate, mode)[0]
