"""Checked, clear marine AIS packets, ITU-R M.1371-6 annexes 2 and 7.

Read the listed position, static/voyage and safety messages only. An HDLC
match on an unsupported message does not publish its bytes or its identity.
"""

from collections import deque
from collections.abc import Iterator
from datetime import UTC, datetime

import numpy as np
from numpy.typing import NDArray

from airsweeper.detectors import hdlc

NAME = "listen_ais"
VERSION = 1
MODES = ("ais",)
CHECK = "HDLC CRC-16 FCS"
MIN_RATE = 24_000
BAUD = 9600
_NEEDED_LENGTHS = frozenset((1, 2, 3, 4, 5, 9, 12, 14, 18, 19, 21, 24, 27))
type Event = tuple[float, str, dict]
type IQ = NDArray[np.complex64]


class _Payload:
    def __init__(self, data: bytes):
        self.size = len(data) * 8
        self.word = int.from_bytes(data, "big")
        self.data = data

    def __call__(self, start: int, width: int, *, signed: bool = False) -> int:
        value = self.word >> (self.size - start - width) & ((1 << width) - 1)
        return value - (1 << width) if signed and value >= 1 << (width - 1) else value

    def text(self, start: int, count: int | None = None) -> str:
        return hdlc.ais_text(self.data, start, count)


def _mmsi(value: int) -> str | None:
    return f"{value:09d}" if 0 < value < 1_000_000_000 else None


def _mmsi_party(value: str, role: str = "sender") -> dict:
    return {"scheme": "mmsi", "role": role, "value": value}


def _position(body: _Payload, item: dict, start: int, *, long_range: bool = False) -> None:
    width, scale = (18, 600) if long_range else (28, 600_000)
    lon = body(start, width, signed=True)
    lat = body(start + width, width - 1, signed=True)
    if abs(lat) <= 90 * scale and abs(lon) <= 180 * scale:
        item.update(position_format="ais", latitude=lat / scale, longitude=lon / scale)


def _speed(item: dict, raw: int, *, whole_knots: bool = False, long_range: bool = False) -> None:
    if raw == (63 if long_range else 1023):
        return
    item["speed_kmh"] = raw * (1.852 if whole_knots or long_range else 0.1852)
    if raw == 1022:
        item["speed_at_least"] = True


def _course(item: dict, raw: int, *, long_range: bool = False) -> None:
    scale = 1 if long_range else 10
    if raw < 360 * scale:
        item["course_deg"] = raw / scale


def _second(item: dict, raw: int) -> None:
    if raw < 60:
        item["timestamp_second"] = raw
    else:
        item["timestamp_status"] = raw  # unavailable, manual, dead reckoning, or inoperative


def _measurement(item: dict, name: str, unit: str, value: float) -> None:
    item[name] = value
    # A voyage report can name the same sender by both MMSI and callsign.
    item.setdefault("measurements", []).append(
        {
            "name": name,
            "unit": unit,
            "value": value,
            "party": {"scheme": "mmsi", "value": item["mmsi"]},
        }
    )


def _ship_position(body: _Payload, item: dict, kind: int) -> None:
    class_a = kind in (1, 2, 3)
    if class_a:
        item["nav_status"] = body(38, 4)
        turn = body(42, 8, signed=True)
        if -127 < turn < 127:
            rate = (turn / 4.733) ** 2
            item["rate_of_turn_deg_min"] = -rate if turn < 0 else rate
        elif abs(turn) == 127:
            # Cannot recover a rate: the sign only says which way the vessel is turning.
            item["turn_direction"] = "port" if turn < 0 else "starboard"
    _speed(item, body(50 if class_a else 46, 10))
    _position(body, item, 61 if class_a else 57)
    course = 116 if class_a else 112
    _course(item, body(course, 12))
    heading = body(course + 12, 9)
    if heading < 360:
        _measurement(item, "heading", "deg", heading)
    _second(item, body(course + 21, 6))
    if kind == 19:
        _static(body, item, name=143, ship=263)
        item["dimensions"] = _dimensions(body, 271)
        item["epfd_type"] = body(301, 4)


def _dimensions(body: _Payload, first: int) -> dict:
    return {
        "to_bow_m": body(first, 9),
        "to_stern_m": body(first + 9, 9),
        "to_port_m": body(first + 18, 6),
        "to_starboard_m": body(first + 24, 6),
    }


def _static(
    body: _Payload,
    item: dict,
    *,
    name: int | None = None,
    call: int | None = None,
    ship: int | None = None,
) -> None:
    if name is not None and (text := body.text(name, 20)):
        item["vessel_name"] = text
    if call is not None and (text := body.text(call, 7)):
        item["callsign"] = text
        item["parties"].append({"scheme": "callsign", "role": "sender", "value": text})
    if ship is not None:
        item["ship_type"] = body(ship, 8)


def _voyage(body: _Payload, item: dict) -> None:
    _static(body, item, name=112, call=70, ship=232)
    item["dimensions"] = _dimensions(body, 240)
    if imo := body(40, 30):
        item["imo"] = imo
    item["epfd_type"] = body(270, 4)
    eta = {
        name: value
        for name, value, low, high in (
            ("month", body(274, 4), 1, 12),
            ("day", body(278, 5), 1, 31),
            ("hour", body(283, 5), 0, 23),
            ("minute", body(288, 6), 0, 59),
        )
        if low <= value <= high
    }
    if eta:
        item["eta"] = eta
    if draught := body(294, 8):
        _measurement(item, "draught", "m", draught / 10)
        if draught == 255:
            item["draught_at_least"] = True
    if destination := body.text(302, 20):
        item["destination"] = destination


def _base_station(body: _Payload, item: dict) -> None:
    _position(body, item, 79)
    item["epfd_type"] = body(134, 4)
    try:
        utc = datetime(
            body(38, 14),
            body(52, 4),
            body(56, 5),
            body(61, 5),
            body(66, 6),
            body(72, 6),
            tzinfo=UTC,
        )
    except ValueError:
        # Unknown dates and the second-60 sentinel must not turn into fabricated UTC.
        return
    item["position_utc"] = utc.isoformat()


def _aircraft(body: _Payload, item: dict) -> None:
    altitude = body(38, 12)
    if altitude < 4095:
        item["altitude_m"] = altitude
        if altitude == 4094:
            item["altitude_at_least"] = True
    _speed(item, body(50, 10), whole_knots=True)
    _position(body, item, 61)
    _course(item, body(116, 12))
    _second(item, body(128, 6))


def _aid(body: _Payload, item: dict) -> None:
    item["aton_type"] = body(38, 5)
    name, extension = body.text(43, 20), body.text(272)
    if extension:
        # A space at character 20 is still part of an extended name.
        name = name.ljust(20) + extension
    if name:
        item["aton_name"] = name
    _position(body, item, 164)
    item["dimensions"] = _dimensions(body, 219)
    item["epfd_type"] = body(249, 4)
    _second(item, body(253, 6))
    item["virtual_aid"] = bool(body(269, 1))


def _fields(data: bytes) -> dict | None:
    body = _Payload(data)
    kind = body(0, 6)
    mmsi = _mmsi(body(8, 30))
    if not mmsi:
        return None
    item = {
        "type": str(kind),
        "message_type": kind,
        "repeat_indicator": body(6, 2),
        "mmsi": mmsi,
        "parties": [_mmsi_party(mmsi)],
        "frame_hex": data.hex(),
        "layout": "AIS payload octets, flags and FCS removed",
    }
    match kind:
        case 1 | 2 | 3 | 18 | 19:
            _ship_position(body, item, kind)
        case 4:
            _base_station(body, item)
        case 5:
            _voyage(body, item)
        case 9:
            _aircraft(body, item)
        case 12 | 14:
            if kind == 12:
                item["sequence_number"] = body(38, 2)
                if receiver := _mmsi(body(40, 30)):
                    item["parties"].append(_mmsi_party(receiver, "receiver"))
                item["retransmit"] = bool(body(70, 1))
            if text := body.text(72 if kind == 12 else 40):
                item["text"] = text
        case 21:
            _aid(body, item)
        case 24:
            part = body(38, 2)
            item["part_number"] = part
            if part == 0 and body.size == 160:
                _static(body, item, name=40)
            elif part == 1 and body.size == 168:
                # Auxiliary craft refer to the mother ship where other vessels put dimensions.
                auxiliary = mmsi.startswith("98")
                _static(body, item, call=90, ship=40)
                if auxiliary:
                    if mother := _mmsi(body(132, 30)):
                        item["mothership_mmsi"] = mother
                else:
                    item["dimensions"] = _dimensions(body, 132)
            else:
                return None
        case 27:
            item["nav_status"] = body(40, 4)
            _position(body, item, 44, long_range=True)
            _speed(item, body(79, 6), long_range=True)
            _course(item, body(85, 9), long_range=True)
            item["gnss_position_current"] = not body(94, 1)
    return item


def _block(iq: IQ, rate: int) -> Iterator[tuple[float, bytes]]:
    """Reuse the sweep's GMSK slicer, NRZI/HDLC checks, training and length rules."""
    base = hdlc.to_rate(iq, rate, BAUD * hdlc.SAMPLES)
    if len(base) < 75 * hdlc.SAMPLES:
        return
    steps = base[1:] * base[:-1].conj()
    power = np.abs(steps)
    # The shortest packet can occupy only about 1% of this block. Keep the
    # bank's quiet filter tails out of the estimate of the two rails.
    active = power > 0.25 * np.quantile(power, 0.995)
    if not active.any():
        return
    phase = hdlc.smooth(np.clip(np.angle(steps), -1.3, 1.3), hdlc.SAMPLES)
    offset = hdlc.level_between(phase[active])
    base = base * np.exp(-1j * offset * np.arange(len(base))).astype(np.complex64)
    for timing, levels in enumerate(hdlc.ais_bits(base)):
        for at, bits, data in hdlc.frames(levels, 7, 128):
            kind = data[0] >> 2
            if (
                kind in _NEEDED_LENGTHS
                and 8 * len(data) in hdlc.AIS_BITS[kind]
                and hdlc.Ais.trained(bits, at)
            ):
                # HDLC returns the first payload bit. The matched filter returns the
                # middle bit of a five-bit window. Report the opening flag instead.
                yield (at - 8 + hdlc.BLOCK // 2 + timing / hdlc.SAMPLES) / BAUD, data


def read(iq: IQ, rate: int, mode: str = "ais") -> Iterator[Event]:
    """Yield checked packets from one tuned channel at 24 kS/s or more.

    Delay is the time of the opening flag. Own one second at a time, with
    enough context to check training and a maximally stuffed frame across edges.
    No count of failed frames is possible at the checked-HDLC interface.

    For independent equiprobable bits in a 20 s cut, at most 4 * 9600 * 20
    opening trials see a flag (1/256) and training (34/65536). For each supported
    type and padded length, six fixed type bits, 16 fixed FCS bits and the closing
    flag bound the chance by 2**-30: each payload has one FCS, and stuffing can
    only make its transmitted bit string longer. There are fewer than 270
    such type/length pairs, so the union bound is under 4e-7 per cut.
    """
    if iq.ndim != 1 or rate < MIN_RATE or mode not in MODES:
        raise ValueError("expected one AIS channel at 24 kS/s or more")
    recent: deque[tuple[float, bytes]] = deque(maxlen=4)
    for start in range(0, len(iq), rate):
        left = max(0, start - rate // 200)
        right = start + rate + round(0.15 * rate)
        for delay, raw in sorted(_block(iq[left:right], rate)):
            at = delay + left / rate
            if not start / rate <= at < start / rate + 1:
                continue
            if any(raw == other and at - prior < 8 / BAUD for prior, other in recent):
                continue
            if item := _fields(raw):
                recent.append((at, raw))
                yield at, CHECK, item
