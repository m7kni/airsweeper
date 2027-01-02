"""Application data from complete, checked and clear DMR packets.

LIP: ETSI TS 100 392-18-1 clause 6. TS 102 361-3 and -4 carry it on UDP port 5017 and in UDT.
LRRP: Motorola binary XML location reports, with the element numbers published by the OK-DMR
(ok-dmrlib), Moto.Net and SDRTrunk projects.
MNIS: the Motorola extended header that names an application in place of an IP header, as
published by SDRTrunk and DSD-FME.
IMPRES: clear battery queries and reply fields documented by node-dmr-lib's BMS parser.
HDAP: Hytera's location, registration and text protocols, as published by OK-DMR.

Every caller has already passed the packet's own CRC. A parser stops at the first field it does
not know. It then says why in "undecoded" and leaves the raw blocks to be read again later.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime

LRRP_TYPES = {
    4: "immediate location request",
    5: "immediate location request",
    6: "immediate location report",
    7: "immediate location report",
    8: "triggered location request",
    9: "triggered location request",
    10: "triggered location answer",
    11: "triggered location answer",
    12: "triggered location report",
    13: "triggered location report",
    14: "triggered location stop request",
    15: "triggered location stop request",
    16: "triggered location stop answer",
    17: "triggered location stop answer",
    18: "unsolicited location report",
    19: "unsolicited location report",
    20: "protocol version request",
    21: "protocol version report",
}
_LRRP_REQUESTS = {4, 5, 8, 9, 14, 15, 20}
# Bytes of a fixed field, "u" for a variable integer, "f" for a variable fraction.
_LRRP_QUERY = {
    **dict.fromkeys((0x33, 0x34, 0x3A, 0x40, 0x50, 0x51, 0x52, 0x53), 0),
    **dict.fromkeys((0x54, 0x57, 0x62, 0x64), 0),
    **dict.fromkeys((0x66, 0x69, 0x74, 0x76), 0),
    **dict.fromkeys((0x61, 0x65, 0x6B, 0x73), 1),
    **dict.fromkeys((0x31, 0x3F, 0x42, 0x44, 0x4A, 0x55, 0x5F, 0x67, 0x71, 0x78), "u"),
    **dict.fromkeys((0x56, 0x60, 0x68, 0x72), "f"),
}
LRRP_RESULTS = {
    0: "success",
    10: "invalid command",
    16: "no GPS",
    22: "duplicate request",
    512: "GPS initialising",
}


class _Reader:
    """Bounded fields. Reading past the end raises, so a cut field is never a value."""

    def __init__(self, data: bytes):
        self.data = data
        self.at = 0

    def __bool__(self) -> bool:
        return self.at < len(self.data)

    def take(self, count: int) -> bytes:
        part = self.data[self.at : self.at + count]
        if len(part) != count:
            raise ValueError("field past the end")
        self.at += count
        return part

    def number(self, count: int) -> int:
        return int.from_bytes(self.take(count))

    def varint(self) -> int:
        value = 0
        for _ in range(5):
            byte = self.number(1)
            value = value << 7 | byte & 127
            if not byte & 128:
                return value
        raise ValueError("overlong integer")

    def fraction(self, *, signed: bool = False) -> float:
        sign = 1
        if signed and self.at < len(self.data) and self.data[self.at] & 64:
            sign = -1
        start = self.at
        whole = self.varint()
        if sign < 0:
            whole ^= 64 << 7 * (self.at - start - 1)
        start = self.at
        return sign * (whole + self.varint() / 128 ** (self.at - start))


def _utc(year, month, day, hour, minute, second) -> str | None:
    try:
        return datetime(year, month, day, hour, minute, second, tzinfo=UTC).isoformat()
    except ValueError:
        return None


def lrrp(data: bytes) -> dict:
    """One location protocol document. A fix needs every field to end inside the document."""
    if len(data) < 2 or data[0] not in LRRP_TYPES:
        return {"undecoded": "unknown location document"}
    result: dict = {"application": "LRRP", "action": LRRP_TYPES[data[0]]}
    fix: dict = {}
    try:
        outer = _Reader(data[1:])
        fields = _Reader(outer.take(outer.varint()))
        if not data[0] & 1 and data[0] != 20:
            # Even document numbers carry their own table of constants.
            fields.take(fields.varint())
        while fields:
            tag = fields.number(1)
            if tag == 0x22:
                result["request_id"] = fields.take(fields.varint()).hex()
            elif tag == 0x23:
                result["request_id"] = fields.take(1).hex()
            elif tag == 0x01:
                # MBXML's global UINTVAR token, not an LRRP-specific element.
                result["global_uintvar"] = fields.varint()
            elif data[0] in _LRRP_REQUESTS:
                size = _LRRP_QUERY.get(tag)
                if size is None:
                    raise ValueError(f"unknown location request field {tag:#04x}")
                if size == "f":
                    value = fields.fraction()
                else:
                    value = fields.varint() if size == "u" else fields.number(int(size))
                name = {
                    0x31: "interval_s",
                    0x65: "level_confidence",
                    0x6B: "unknown_uint8",
                    0x73: "require_level_confidence",
                }.get(tag)
                if name:
                    result[name] = value
            elif tag in (0x34, 0x35):
                if tag == 0x35 and fields.varint() != 5:
                    raise ValueError("unknown location time")
                v = fields.number(5)
                fix["fix_time"] = _utc(
                    v >> 26, v >> 22 & 15, v >> 17 & 31, v >> 12 & 31, v >> 6 & 63, v & 63
                )
            elif tag == 0x36:
                result["protocol_version"] = fields.varint()
            elif tag in (0x37, 0x38, 0x39):
                code = 0 if tag == 0x38 else fields.varint()
                result.update(result_code=code, result=LRRP_RESULTS.get(code, "unknown"))
                if tag == 0x39:
                    fields.take(fields.varint())
            elif tag in (0x51, 0x54, 0x55, 0x66, 0x69, 0x6A):
                lat, lon = fields.number(4), fields.number(4)
                # Latitude is a sign and a magnitude, longitude is two's complement.
                fix["latitude"] = (lat & 0x7FFFFFFF) * 180 / 2**32 * (-1 if lat >> 31 else 1)
                fix["longitude"] = ((lon ^ 0x80000000) - 0x80000000) * 360 / 2**32
                if tag in (0x51, 0x54, 0x55):
                    fix["accuracy_m"] = fields.fraction()
                if tag in (0x54, 0x55, 0x69, 0x6A):
                    fix["altitude_m"] = fields.fraction(signed=True)
                if tag in (0x54, 0x55, 0x6A):
                    fix["altitude_accuracy_m"] = fields.fraction()
            elif tag == 0x56:
                fix["course_deg"] = fields.number(1) * 2
            elif tag == 0x6C:
                fix["speed_kmh"] = round(fields.fraction() * 3.6, 3)
            elif tag == 0x70:
                fix["vertical_speed_ms"] = fields.fraction(signed=True)
            elif tag in (0x65, 0x6B, 0x73):
                value = fields.number(1)
                result[
                    {
                        0x65: "level_confidence",
                        0x6B: "unknown_uint8",
                        0x73: "require_level_confidence",
                    }[tag]
                ] = value
            else:
                raise ValueError(f"unknown location report field {tag:#04x}")
    except ValueError as error:
        # The packet check covers the fields already read, a whole coordinate pair included.
        result["undecoded"] = str(error)
    if fix.get("fix_time") is None:
        fix.pop("fix_time", None)
    if fix.get("course_deg", 0) >= 360:
        fix.pop("course_deg")
    if "latitude" in fix:
        fix["position_format"] = "dmr-lrrp"
    if "speed_kmh" in fix:
        fix["measurements"] = [{"name": "speed", "value": fix["speed_kmh"], "unit": "km/h"}]
    return {**result, **fix}


def lip_motion(speed: int, direction: int) -> dict:
    """Table 6.45 speed codes and 22.5 degree steps. Code 127 is an unknown speed."""
    result: dict = {}
    if speed < 127:
        kmh = float(speed) if speed < 29 else round(16 * 1.038 ** (speed - 13), 1)
        result["speed_kmh"] = kmh
        result["measurements"] = [{"name": "speed", "value": kmh, "unit": "km/h"}]
        if kmh:
            result["course_deg"] = direction * 22.5
    return result


def lip(data: bytes) -> dict:
    """The short location report, 76 bits. Other reports keep their raw bytes only."""
    value = int.from_bytes(data[:10]) if len(data) >= 10 else -1
    if value < 0 or value >> 78:
        return {"application": "LIP", "undecoded": "not a short location report"}
    lon, lat = value >> 51 & 0x1FFFFFF, value >> 27 & 0xFFFFFF
    error = value >> 24 & 7
    result = {
        "application": "LIP",
        "action": "short location report",
        "elapsed_code": value >> 76 & 3,
        "error_code": error,
        **lip_motion(value >> 17 & 127, value >> 13 & 15),
    }
    if not value >> 12 & 1:
        result["reason_code"] = value >> 4 & 255
    if error == 7:
        return {**result, "undecoded": "no valid position"}
    return {
        **result,
        "position_format": "dmr-lip",
        "latitude": ((lat ^ 0x800000) - 0x800000) * 180 / 2**24,
        "longitude": ((lon ^ 0x1000000) - 0x1000000) * 360 / 2**25,
    }


_GPS = re.compile(
    rb"([AV])(\d{6}|.{6})(\d{6}|.{6})([NS])(\d{4}\.\d{4})([EW])(\d{5}\.\d{4})(.{3})(.{3})",
    re.DOTALL,
)


def gps_text(data: bytes) -> dict:
    """The 40 character GPS record of Hytera radios, NMEA degrees and minutes, knots."""
    match = _GPS.fullmatch(data)
    if not match or match[1] != b"A":
        return {}
    clock, date, ns, lat, ew, lon, speed, course = (v.decode("latin1") for v in match.groups()[1:])
    values = [int(v[:-7]) + float(v[-7:]) / 60 for v in (lat, lon)]
    if values[0] > 90 or values[1] > 180 or max(float(lat[-7:]), float(lon[-7:])) >= 60:
        return {}
    result: dict = {
        "position_format": "dmr-hytera",
        "latitude": values[0] * (-1 if ns == "S" else 1),
        "longitude": values[1] * (-1 if ew == "W" else 1),
    }
    if (clock + date).isdecimal() and (
        when := _utc(
            2000 + int(date[4:]),
            int(date[2:4]),
            int(date[:2]),
            int(clock[:2]),
            int(clock[2:4]),
            int(clock[4:]),
        )
    ):
        result["fix_time"] = when
    if re.fullmatch(r"\d+(\.\d*)?|\.\d+", speed.strip("\0 ")):
        knots = float(speed.strip("\0 "))
        result["speed_kmh"] = round(knots * 1.852, 3)
        result["measurements"] = [{"name": "speed", "value": knots, "unit": "kn"}]
    if course.strip("\0 ").isdecimal() and int(course.strip("\0 ")) < 360:
        result["course_deg"] = int(course.strip("\0 "))
    return result


# Where the GPS record starts in each location message, after opcode and length.
_LP_FIX = {0xA002: 10, 0xA003: 10, 0xB003: 5, 0xC003: 15, 0xD003: 8, 0xD004: 10}
_LP_NAMES = {
    0xA0: "immediate location",
    0xB0: "emergency location",
    0xC0: "triggered location",
    0xD0: "conditional location",
}
_RRS = {
    1: "deregistration",
    2: "online check",
    3: "registration",
    128: "registration answer",
    130: "online check answer",
}


def hytera(data: bytes) -> dict:
    """One HDAP message: service, opcode, length, body, sum and end byte."""
    if len(data) < 7 or (size := int.from_bytes(data[3:5])) + 7 > len(data):
        return {"undecoded": "not a Hytera message"}
    if data[size + 6] != 3 or (0x33 - 1 - sum(data[1 : size + 5])) & 255 != data[size + 5]:
        return {"undecoded": "Hytera message sum"}
    service, opcode, body = data[0] & 127, int.from_bytes(data[1:3]), data[5 : size + 5]
    if service == 8 and opcode >> 8 in _LP_NAMES:
        result = {"application": "Hytera location", "action": _LP_NAMES[opcode >> 8]}
        at = _LP_FIX.get(opcode)
        if at is None:
            return result
        fix = gps_text(body[at : at + 40])
        if not fix:
            return {**result, "undecoded": "no valid position"}
        return {**result, **fix}
    if service == 17 and opcode in _RRS and len(body) >= 4:
        return {
            "application": "Hytera registration",
            "action": _RRS[opcode],
            "radio": int.from_bytes(body[1:4]),
        }
    if service == 9 and opcode & 0x40FF in (0xA1, 0xB1) and len(body) >= 12:
        text = _utf16(body[12:])
        return {
            "application": "Hytera text",
            "group_text": opcode & 255 == 0xB1,
            "text_destination": int.from_bytes(body[5:8]),
            "text_source": int.from_bytes(body[9:12]),
            **({"text": text} if text else {"undecoded": "text encoding"}),
        }
    return {"application": "Hytera", "undecoded": f"Hytera service {service} code {opcode:#06x}"}


def _utf16(data: bytes) -> str | None:
    """Little endian text without its subject line break or trailing nulls."""
    try:
        text = data.decode("utf-16-le").rstrip("\0").removeprefix("\r\n")
    except UnicodeDecodeError:
        return None
    # The databases cannot store a null inside text.
    return None if "\0" in text else text or None


ARS_ACTIONS = {
    0: "device registration",
    1: "device deregistration",
    4: "presence query",
    5: "user registration",
    6: "user deregistration",
    7: "user registration acknowledgement",
    15: "registration acknowledgement",
}


def ars(data: bytes) -> dict:
    """Motorola registration. A password field is never copied out of the raw bytes."""
    if len(data) < 3 or int.from_bytes(data[:2]) != len(data) - 2:
        return {"undecoded": "registration length"}
    flag = data[2]
    result = {
        "application": "ARS",
        "action": ARS_ACTIONS.get(flag & 15, "unknown"),
        "pdu_type": flag & 15,
        "extension": bool(flag & 128),
        "acknowledgement": bool(flag & 64),
        "priority": bool(flag & 32),
        "control": bool(flag & 16),
    }
    if flag & 15 not in (0, 5):
        return result
    fields = _Reader(data[3:])
    try:
        if flag & 128:
            result["registration_event"] = {1: "initial", 2: "refresh"}.get(
                fields.number(1) >> 5 & 3, "unknown"
            )
        for name in ("device", "user"):
            value = fields.take(fields.number(1))
            if value and value.isascii() and value.decode("ascii").isprintable():
                result["registered_" + name] = value.decode("ascii")
    except ValueError:
        # Registrations without the optional names end here.
        pass
    return result


def tms(data: bytes) -> dict:
    """Motorola text. The count excludes itself. Text is UTF-16, low byte first."""
    if len(data) >= 4 and data[:4].isdigit() and int(data[:4]) * 2 == len(data) - 4:
        text = _utf16(data[4:])
        return {"application": "TMS", **({"text": text} if text else {})}
    if len(data) < 4 or int.from_bytes(data[:2]) != len(data) - 2:
        return {"undecoded": "text length"}
    flag = data[2]
    result = {
        "application": "TMS",
        "message_type": flag & 15,
        "acknowledgement": bool(flag & 64),
        "flags": flag,
    }
    if flag & 15:
        return result
    fields = _Reader(data[3:])
    try:
        address = fields.take(fields.number(1))
        if address and address.isascii() and address.decode("ascii").isprintable():
            result["text_address"] = address.decode("ascii")
        if flag & 128:
            head = fields.number(1)
            result["sequence"] = head & 127
            if head & 128:
                result["encoding"] = fields.number(1)
                if result["encoding"] & 128:
                    return {**result, "undecoded": "text header"}
    except ValueError:
        return {**result, "undecoded": "text header"}
    if fields:
        text = _utf16(data[3 + fields.at :])
        result.update({"text": text} if text else {"undecoded": "text encoding"})
    return result


_LOCN = re.compile(rb"A(\d{6})(\d{6})([NS])(\d{4}\.\d{4})([EW])(\d{5}\.\d{4})")


def locn(data: bytes) -> dict:
    """Motorola's text location, as DSD-FME reads it. Fields after the place are not known."""
    match = _LOCN.search(data)
    # Six blanks stand for the speed and course that the shared record would have next.
    if match and (fix := gps_text(match[0] + b" " * 6)):
        return {"application": "LOCN", **fix, "position_format": "dmr-locn"}
    return lrrp(data)


# The application octet of a Motorola MNIS header.
MNIS = {1: ("LOCN", locn), 17: ("LRRP", lrrp), 51: ("ARS", ars)}


def mnis(header: bytes, data: bytes) -> dict:
    """The extended header holds the first three octets of the application's message."""
    known = MNIS.get(header[4])
    result = {"mnis_application": header[4], "mnis_packet": int.from_bytes(header[5:7])}
    if not known:
        return {**result, "undecoded": f"Motorola application {header[4]:#04x}"}
    return {**result, **known[1](_declared(known[0], header[7:10] + data))}


def _declared(name: str, data: bytes) -> bytes:
    """Drop fill beyond the application's own length. The header has no pad count for it."""
    if name == "ARS":
        size = int.from_bytes(data[:2]) + 2
        return data[:size] if size <= len(data) and not any(data[size:]) else data
    return data


_BATTERY_QUERIES = {
    b"\x01\x01\x01": "static",
    b"\x01\x01\x02": "dynamic",
    b"\x01\x02\x01\x02": "both",
}


def _decrypt_int(value: int, bits: int, key: int) -> int:
    """Rotate a little-endian IMPRES integer by the serial key and remove 0xD8."""
    mask = (1 << bits) - 1
    rotate = 1 << (bits - 1)
    for _ in range(key & 15):
        if value & 1:
            value = (value >> 1) | rotate
        else:
            value >>= 1
    return (value - 0xD8) & mask


def _decrypt_date(value: int, key1: int, key2: int) -> str | None:
    """IMPRES packed manufacture date, rotated by the serial-derived key."""
    key = (key2 >> 4) ^ (key1 & 0xF)
    for _ in range(max(1, key)):
        if value & 1:
            value = (value >> 1) | 0x8000
        else:
            value >>= 1
    value += 10048
    year = (value >> 9) + 1980
    month = value >> 5 & 0xF
    day = value & 0x1F
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def _battery(data: bytes) -> dict:
    """Clear IMPRES query data and full reply fields. Unknown opcodes stay opaque."""
    result: dict = {"application": "Motorola battery"}
    if data == b"\x01\0":
        return {**result, "action": "discovery"}
    if data[:1] == b"\x04" and (kind := _BATTERY_QUERIES.get(data[3:])):
        return {
            **result,
            "action": "query",
            "request_id": int.from_bytes(data[1:3], "little"),
            "battery_data": kind,
        }
    if data[:1] != b"\x05" or len(data) < 4:
        return {**result, "undecoded": "unknown battery packet"}
    result.update(action="query reply", request_id=int.from_bytes(data[1:3], "little"))
    status = data[3]
    result["result_code"] = status
    length = len(data)
    if status:
        return result if length == 4 else {**result, "undecoded": "battery reply length"}
    # A successful response has a six-byte serial followed by static, dynamic, or both blocks.
    if not (length == 31 or 91 <= length <= 111 or length >= 112):
        return {**result, "undecoded": "battery reply length"}
    key1, key2 = data[4], data[9]
    result["battery_serial"] = data[4:10][::-1].hex().upper()
    measurements = []
    if length == 31 or length >= 112:
        chemistry = {1: "NiCd", 2: "NiMH", 3: "Li-ion"}.get(data[10], f"code {data[10]}")
        result["chemistry"] = chemistry
        kit = data[11:23].split(b"\0", 1)[0].decode("ascii", "replace").strip()
        if kit:
            result["kit_number"] = kit
        rated = data[23] * 25
        measurements.append({"name": "rated_capacity", "value": rated, "unit": "mAh"})
        result["software_version"] = round((data[24] >> 4) + 0.1 * (data[24] & 15), 1)
        if manufactured := _decrypt_date(int.from_bytes(data[25:27], "little"), key1, key2):
            result["manufacture_date"] = manufactured
        result["day_of_initial_use"] = _decrypt_int(int.from_bytes(data[27:29], "little"), 16, key1)
    if length > 31:
        dynamic = data[31 if length >= 112 else 10 :]
        voltage = int.from_bytes(dynamic[28:30], "little") / 100 + 0.135
        temperature = dynamic[31] + dynamic[30] / 256
        measurements.extend(
            (
                {"name": "battery_voltage", "value": voltage, "unit": "V"},
                {"name": "battery_temperature", "value": temperature, "unit": "C"},
            )
        )
        sense = int.from_bytes(dynamic[0:2], "little") / 100000
        if sense:
            capacity = int(1000 * dynamic[2] / (2048 * sense))
            potential = int(1000 * _decrypt_int(dynamic[3], 8, key1) / (2048 * sense))
            measurements.extend(
                (
                    {"name": "battery_remaining_capacity", "value": capacity, "unit": "mAh"},
                    {"name": "battery_potential_capacity", "value": potential, "unit": "mAh"},
                )
            )
        cycles = [
            int.from_bytes(dynamic[32 + 2 * index : 34 + 2 * index], "little")
            for index in range(10)
        ]
        total_cycles = sum(cycles)
        others = total_cycles - cycles[0]
        if cycles[0] >= others:
            total_cycles = cycles[0]
        measurements.append(
            {"name": "battery_cycle_count", "value": total_cycles, "unit": "cycles"}
        )
        charge = dynamic[80] if len(dynamic) == 81 else dynamic[-1]
        if charge <= 100:
            measurements.append({"name": "battery_charge", "value": charge, "unit": "%"})
    return {**result, "measurements": measurements}


_PORTS = {
    4004: "Motorola control",
    4008: "Motorola telemetry",
    4009: "Motorola over the air programming",
    4013: "Motorola job tickets",
    4069: "Motorola SCADA",
}


_READ_PORTS = {4001, 4005, 4007, 4012, 5007, 5016, 5017, 3002, 3003, 3004}


def udp(port, data: bytes, source=None) -> dict:
    """A named service on its own port. Anything else says so and keeps its raw blocks.

    A radio answers from the service's port, whatever port the server asked from."""
    if port not in _READ_PORTS and source in _READ_PORTS:
        port = source
    if port == 4001:
        return lrrp(data)
    if port == 4005:
        return ars(data)
    if port == 4007:
        return tms(data)
    if port == 4012:
        return _battery(data)
    if port == 5017:
        return lip(data)
    if port in (3002, 3003, 3004):
        return hytera(data)
    if port == 5007 and len(data) >= 9 and len(data) == 9 + 2 * data[0]:
        text = _utf16(data[9:])
        return {"application": "Vertex text", **({"text": text} if text else {})}
    if port == 5016:
        try:
            text = data.decode("utf-16-be").rstrip("\0")
        except UnicodeDecodeError:
            text = "\0"
        if "\0" in text:
            return {"undecoded": "text encoding"}
        return {"application": "ETSI text", **({"text": text} if text else {})}
    name = _PORTS.get(port)
    return {
        **({"application": name} if name else {}),
        "undecoded": "no UDP port" if port is None else f"UDP port {port}",
    }


def short_data(data: bytes) -> dict:
    """Hytera radios put the same GPS record inside binary defined short data."""
    for match in _GPS.finditer(data):
        if fix := gps_text(match[0]):
            return {"application": "Hytera location", **fix}
    return {}


_WEAK = frozenset({"basic", "Caltta BP", "Hytera basic"})
# DSD-FME normalised DMR voice algorithm IDs for Basic Privacy and weak scrambling.
DMR_WEAK_ALGORITHMS = frozenset({0x00, 0x01, 0x20, 0x26, 0x68})


def weak_privacy(hidden: dict) -> bool:
    """Whether a signalled cipher is weak obfuscation, not an unknown secret key."""
    return hidden.get("protection") == "obfuscated"


def privacy(header: bytes) -> dict | None:
    """Encryption signalled by an extended header, else None. No key material is returned."""
    maker = header[1]
    if maker == 16 and header[0] >> 4 != 1 and header[2] & 15 == 1:
        code = header[2] >> 4 & 7
        names = {0: "basic", 1: "RC4", 2: "DES", 4: "AES-128", 5: "AES-256"}
        name = names.get(code, f"code {code}")
        return {
            "algorithm": name,
            "key_id": header[3],
            "protection": "obfuscated" if name in _WEAK else "encrypted",
        }
    if maker in (8, 104) and header[0] >> 4 != 1 and header[2]:
        names = {1: "Hytera basic", 2: "Hytera enhanced"}
        name = names.get(header[2], f"Hytera {header[2]}")
        return {
            "algorithm": name,
            "key_id": header[3],
            "protection": "obfuscated" if name in _WEAK else "encrypted",
        }
    # A Vertex Standard maker identifier alone carries no privacy evidence.
    return None


def voice_privacy(header: bytes) -> dict | None:
    """Encryption signalled by a voice privacy indicator (DMR PI header), else None."""
    algorithm = header[0]
    maker = header[1]
    key_id = header[2]
    if maker == 0x10:
        # Motorola DMRA voice PI: algorithm in byte 0, key ID in byte 2.
        names = {
            0: "basic",
            1: "RC4",
            2: "DES",
            4: "AES-128",
            5: "AES-256",
            6: "Caltta BP",
        }
        name = (
            names.get(algorithm & 7, f"code {algorithm:02X}")
            if algorithm < 0x28
            else (f"code {algorithm:02X}")
        )
    elif maker == 0x68:
        # Hytera Enhanced voice PI: 1/0x68 is Basic Privacy, 2/0xD0 is Enhanced RC4.
        names = {
            0x01: "Hytera basic",
            0x68: "Hytera basic",
            0x02: "Hytera enhanced",
            0xD0: "Hytera enhanced",
        }
        name = names.get(algorithm, f"Hytera {algorithm:02X}")
    elif maker == 0x0A:
        # Kirisun privacy variants; all use an unknown secret key here.
        name = f"Kirisun {algorithm:02X}"
    else:
        return None
    return {
        "algorithm": name,
        "key_id": key_id,
        "protection": "obfuscated" if name in _WEAK else "encrypted",
    }
