"""Private EN 13757-4 link data, Wize LD1200/Rev 1.x clear L6/L7 and SUN-FSK headers.

Wize Rev 1.0/1.1/1.2 exchange framing (CI=0x20, L6Ctrl/L6NetwId/L6Cpt/L6App,
L6 footer, and clear INSTPING/INSTPONG L7 payloads) follows the MIT-licensed
GRDF/OpenWize reference stack (`proto_private.h`, `proto.c`, `app_layer.h`,
revision db1f90b1). The LD CRC-8 follows WizeAlliance/Wize-Long-Distance-Modulations
(`LDlib.c`, revision 0c48da01). Neither CRC authenticates the sender.
"""

import math
import struct
from datetime import date, datetime

import numpy as np
from scipy import signal

from airsweeper import listen_knx, listen_sun
from airsweeper.detectors import srd, telemetry
from airsweeper.framing import crc8, crc16
from airsweeper.listen_noise import label
from airsweeper.listen_srd import bursts, frames

NAME = "listen_meters"
VERSION = 8
MODES = ("mbus-2400", "mbus-n-b", "wmbus", "knx-rf", "wize-ld1200", "zigbee-subghz")

_WIZE_CONTROL = {
    0x06: "inst-pong",
    0x44: "data",
    0x46: "inst-ping",
    0x54: "data-prio",
}


# M-Bus variable data structure, https://m-bus.com/documentation-wired/08-appendix
_UNITS = (
    ("energy", "Wh", -3),
    ("energy", "J", 0),
    ("volume", "m³", -6),
    ("mass", "kg", -3),
    None,
    ("power", "W", -3),
    ("power", "J/h", 0),
    ("volume_flow", "m³/h", -6),
    ("volume_flow", "m³/min", -7),
    ("volume_flow", "m³/s", -9),
    ("mass_flow", "kg/h", -3),
)


_MEDIUM = {
    0x00: "other",
    0x01: "oil",
    0x02: "electricity",
    0x03: "gas",
    0x04: "heat",
    0x05: "steam",
    0x06: "hot water",
    0x07: "water",
    0x08: "heat cost allocator",
    0x09: "compressed air",
    0x0A: "cooling (outlet)",
    0x0B: "cooling (inlet)",
    0x0C: "heat (inlet)",
    0x0D: "combined heat and cooling",
    0x0E: "bus system",
    0x0F: "unknown",
    0x15: "warm water",
    0x16: "cold water",
    0x17: "dual water",
    0x18: "pressure",
    0x19: "A/D converter",
    0x1A: "smoke",
    0x1B: "room sensor",
}


def _manufacturer_code(manufacturer):
    letters = [(manufacturer >> shift) & 31 for shift in (10, 5, 0)]
    if manufacturer < 0x8000 and all(1 <= n <= 26 for n in letters):
        return "".join(chr(64 + n) for n in letters)
    return None


def _labels(result, manufacturer, medium, prefix=""):
    if code := _manufacturer_code(manufacturer):
        result[prefix + "manufacturer_code"] = code
    if medium in _MEDIUM:
        result[prefix + "medium_name"] = _MEDIUM[medium]


_TIME_UNITS = ("s", "min", "h", "d")
_VIF_FB = {
    0x00: ("energy", "MWh", -1),
    0x01: ("energy", "MWh", 0),
    0x08: ("energy", "GJ", -1),
    0x09: ("energy", "GJ", 0),
    0x10: ("volume", "m³", 2),
    0x11: ("volume", "m³", 3),
    0x18: ("mass", "t", 2),
    0x19: ("mass", "t", 3),
    0x1A: ("relative_humidity", "%", -1),
    0x1B: ("relative_humidity", "%", 0),
    0x21: ("volume", "ft³", -1),
    0x22: ("volume", "US gal", -1),
    0x23: ("volume", "US gal", 0),
    0x24: ("volume_flow", "US gal/min", -3),
    0x25: ("volume_flow", "US gal/min", 0),
    0x26: ("volume_flow", "US gal/h", 0),
    0x28: ("power", "MW", -1),
    0x29: ("power", "MW", 0),
    0x30: ("power", "GJ/h", -1),
    0x31: ("power", "GJ/h", 0),
}
_VIF_FD_TEXT = {
    0x0C: "model",
    0x0D: "hardware_version",
    0x0E: "firmware_version",
    0x0F: "software_version",
}


def _extended_unit(vif, ext):
    if vif == 0xFB:
        if 0x58 <= ext <= 0x67:
            names = (
                "flow_temperature",
                "return_temperature",
                "temperature_difference",
                "external_temperature",
            )
            return names[(ext - 0x58) // 4], "°F", ext % 4 - 3
        if 0x70 <= ext <= 0x77:
            return ("cold_warm_temperature_limit", "°C", ext % 4 - 3)
        return _VIF_FB.get(ext)
    if 0x40 <= ext < 0x50:
        return "voltage", "V", ext % 16 - 9
    if 0x50 <= ext < 0x60:
        return "current", "A", ext % 16 - 12
    if ext == 0x3A:
        return "dimensionless", "", 0
    if 0x6C <= ext <= 0x6F:
        return "battery_operating_time", ("h", "d", "month", "year")[ext % 4], 0
    if 0x24 <= ext <= 0x27:
        return "storage_interval", _TIME_UNITS[ext % 4], 0
    if 0x2C <= ext <= 0x2F:
        return "duration_since_readout", _TIME_UNITS[ext % 4], 0
    return None


_TIME_PER = {
    0x20: "s",
    0x21: "min",
    0x22: "h",
    0x23: "d",
    0x24: "week",
    0x25: "month",
    0x26: "year",
}


def _apply_vifes(unit, extensions):
    """Apply standard VIFE modifiers; return (name, unit, exponent, scale) or None."""
    name, label, exponent = unit
    scale = 1.0
    for raw in extensions:
        code = raw & 0x7F
        if code in (0x3A, 0x3B, 0x3C, 0x3E, 0x7E):
            continue
        if code in _TIME_PER:
            period = _TIME_PER[code]
            if name == "volume" and period == "h":
                name = "volume_flow"
                # Only m³/h shares the base m³ numeric scale; ft³ and US gal
                # per hour keep their own unit instead of being mislabelled.
                label = "m³/h" if label == "m³" else f"{label}/h"
            elif name == "energy" and period == "h":
                name = "power"
                # Wh/h is exactly W; J, MWh and GJ per hour need their own
                # source-derived unit unless the numeric value is converted.
                label = "W" if label == "Wh" else f"{label}/h"
            else:
                label = f"{label}/{period}"
            continue
        if 0x70 <= code <= 0x77:
            scale *= 10 ** (code - 0x76)
            continue
        if code == 0x7D:
            scale *= 1000.0
            continue
        return None
    return name, label, exponent, scale


_COMPACT_FORMATS: dict[tuple[int, int, int, int], list[tuple[bytes, bytes]]] = {}


def _unit(vif):
    if 32 <= vif < 40:
        return ("on_time" if vif < 36 else "operating_time", ("s", "min", "h", "d")[vif % 4], 0)
    if vif < 88:
        spec = _UNITS[vif // 8]
        if spec:
            return spec[0], spec[1], spec[2] + vif % 8
    if 88 <= vif < 108:
        return (
            (
                "flow_temperature",
                "return_temperature",
                "temperature_difference",
                "external_temperature",
                "pressure",
            )[(vif - 88) // 4],
            ("bar" if vif >= 104 else "K" if 96 <= vif < 100 else "°C"),
            vif % 4 - 3,
        )
    if vif == 0x6E:
        return "heat_cost_allocation", "HCA", 0
    if 0x70 <= vif <= 0x77:
        return (
            "averaging_duration" if vif < 0x74 else "actuality_duration",
            _TIME_UNITS[vif % 4],
            0,
        )
    return None


def _record_time(data):
    point = data[-2:]
    year = (point[0] >> 5) | ((point[1] & 0xF0) >> 1)
    day, month = point[0] & 31, point[1] & 15
    if year > 99 or (len(data) == 4 and data[0] & 128):
        return None
    try:
        if len(data) == 2:
            return "date", date(2000 + year, month, day).isoformat()
        return "date_time", datetime(2000 + year, month, day, data[1] & 31, data[0] & 63).isoformat(
            timespec="minutes"
        )
    except ValueError:
        return None


def _ascii(data):
    # Mode 1 sends the least significant (last) character first.
    if data and all(32 <= c <= 126 for c in data):
        return data[::-1].decode("ascii").strip() or None
    return None


def _number(code, lvar, data):
    if not data:
        return None
    if code == 5 or (lvar is not None and 0xF0 <= lvar <= 0xFA):
        fmt = {4: "<f", 8: "<d"}.get(len(data))
        if fmt is None:
            return None
        value = struct.unpack(fmt, data)[0]
        return value if math.isfinite(value) else None
    if code in (9, 10, 11, 12, 14) or (lvar is not None and 0xC0 <= lvar < 0xE0):
        # EN 13757-3 fixed BCD may carry a minus in its highest nibble;
        # variable BCD carries the sign in LVAR instead.
        digits = data[::-1].hex()
        minus = digits.startswith("f") if lvar is None else lvar >= 0xD0
        digits = digits.removeprefix("f") if lvar is None else digits
        return int(digits) * (-1 if minus else 1) if digits.isdecimal() else None
    if code == 13 and (lvar is None or lvar < 0xE0):
        return None
    return int.from_bytes(data, "little", signed=True)


def _parse_vif_header(vif_bytes):
    if not vif_bytes:
        return None
    header = vif_bytes[0]
    vif = header & 0x7F
    if header == 0x7C:
        if len(vif_bytes) < 2:
            return None
        length = vif_bytes[1]
        end = 2 + length
        if end > len(vif_bytes):
            return None
        return header, vif, b"", _ascii(vif_bytes[2:end])
    extensions = vif_bytes[1:]
    if extensions and extensions[-1] & 0x80:
        return None
    return header, vif, extensions, None


def _decode_record(dif_bytes, vif_bytes, data, lvar, index):
    first = dif_bytes[0]
    code = first & 15
    parsed = _parse_vif_header(vif_bytes)
    if parsed is None:
        return None, None
    header, vif, extensions, custom_unit = parsed
    entry = {
        "dif": dif_bytes.hex(),
        "vif": vif_bytes.hex(),
        "data_hex": data.hex(),
        "function": first >> 4 & 3,
    }
    if lvar is not None:
        entry["lvar"] = lvar
    storage, tariff, subunit = (first >> 6) & 1, 0, 0
    for i, dife in enumerate(dif_bytes[1:]):
        storage |= (dife & 15) << (1 + 4 * i)
        tariff |= (dife >> 4 & 3) << (2 * i)
        subunit |= (dife >> 6 & 1) << i
    if storage:
        entry["storage"] = storage
    if tariff:
        entry["tariff"] = tariff
    if subunit:
        entry["subunit"] = subunit
    if custom_unit is not None:
        entry["custom_unit"] = custom_unit
    primary = None
    remaining = extensions
    if header in (0xFB, 0xFD) and remaining:
        primary = remaining[0] & 0x7F
        remaining = remaining[1:]
    simple_modifiers = all(ext & 0x7F in (0x3A, 0x3B, 0x3C, 0x3E, 0x7E) for ext in remaining)
    if simple_modifiers and (
        (vif == 0x6C and code == 2)
        or (vif == 0x6D and code == 4)
        or (header == 0xFD and primary in (0x30, 0x70) and code in (2, 4))
    ):
        if decoded := _record_time(data):
            entry[decoded[0]] = decoded[1]
        return entry, None
    if header == 0xFD and lvar is not None and lvar < 0xC0 and primary in _VIF_FD_TEXT:
        if text := _ascii(data):
            entry[_VIF_FD_TEXT[primary]] = text
        return entry, None
    unit = _unit(vif) if primary is None else _extended_unit(header, primary)
    if unit is None:
        return entry, None
    applied = _apply_vifes(unit, remaining)
    if applied is None:
        return entry, None
    name, label, exponent, scale = applied
    value = _number(code, lvar, data)
    if value is None:
        return entry, None
    value *= 10**exponent * scale
    if math.isfinite(value):
        return entry, {"name": f"{name}_{index}", "unit": label, "value": value}
    return entry, None


def _format_signature(entries):
    raw = b"".join(dif + vif for dif, vif in entries)
    return crc16(raw, 0x3D65, 0) ^ 0xFFFF


def records(body, *, format_key=None):
    values = []
    readings = []
    format_entries = []
    pos = 0
    while pos < len(body):
        first = pos
        dif = body[pos]
        pos += 1
        if dif == 47:
            continue
        if dif == 0x0F:
            block = body[pos:]
            values.append(
                {
                    "dif": "0f",
                    "function": dif >> 4 & 3,
                    "data_hex": block.hex(),
                    "manufacturer_hex": block.hex(),
                }
            )
            break
        code = dif & 15
        if code == 15:
            break
        while body[pos - 1] & 128 and pos < len(body):
            pos += 1
        if pos == len(body):
            break
        marker = pos
        header = body[pos]
        pos += 1
        if header == 0x7C:
            if pos == len(body) or (end := pos + 1 + body[pos]) > len(body):
                break
            pos = end
        else:
            while body[pos - 1] & 128 and pos < len(body):
                pos += 1
            if body[pos - 1] & 128:
                break
        vif_end = pos
        n = (0, 1, 2, 3, 4, 4, 6, 8, 0, 1, 2, 3, 4, 0, 6)[code]
        lvar = None
        if code == 13:
            if pos == len(body) or body[pos] > 0xFA:
                break
            lvar = body[pos]
            n = lvar if lvar < 0xC0 else lvar & 15
            pos += 1
        if pos + n > len(body):
            break
        data = body[pos : pos + n]
        dif_bytes = body[first:marker]
        vif_bytes = body[marker:vif_end]
        entry, reading = _decode_record(dif_bytes, vif_bytes, data, lvar, len(values) + 1)
        if entry is None:
            break
        values.append(entry)
        if reading:
            readings.append(reading)
        format_entries.append((dif_bytes, vif_bytes))
        pos += n
    result = {"records": values, "measurements": readings}
    if format_entries:
        signature = _format_signature(format_entries)
        result["format_signature"] = signature
        if format_key is not None:
            _COMPACT_FORMATS[(*format_key, signature)] = format_entries
    return result


def _decode_compact(entries, data, data_crc):
    pos = 0
    chunks = []
    values = []
    readings = []
    for index, (dif_bytes, vif_bytes) in enumerate(entries, 1):
        code = dif_bytes[0] & 15
        n = (0, 1, 2, 3, 4, 4, 6, 8, 0, 1, 2, 3, 4, 0, 6)[code]
        lvar = None
        record_start = pos
        if code == 13:
            if pos >= len(data):
                return None
            lvar = data[pos]
            pos += 1
            n = lvar if lvar < 0xC0 else lvar & 15
        if pos + n > len(data):
            return None
        chunk = data[pos : pos + n]
        pos += n
        entry, reading = _decode_record(dif_bytes, vif_bytes, chunk, lvar, index)
        if entry is None:
            return None
        values.append(entry)
        if reading:
            readings.append(reading)
        chunks.append(dif_bytes + vif_bytes + data[record_start:pos])
    if pos != len(data):
        return None
    full = b"".join(chunks)
    if (crc16(full, 0x3D65, 0) ^ 0xFFFF) != data_crc:
        return None
    return {"records": values, "measurements": readings}


# Diehl meter manufacturer codes used by PRIOS / Izar frames (wmbusmeters
# diehl_manufacturers): DME, EWT, HYD, SAP and SPL.
_DIEHL_PRIOS_MANUFACTURERS = frozenset({"DME", "EWT", "HYD", "SAP", "SPL"})
_DIEHL_PRIOS_ALARMS = (
    (0x008000, "leakage"),
    (0x002000, "meter_blocked"),
    (0x800000, "back_flow"),
    (0x400000, "underflow"),
    (0x200000, "overflow"),
    (0x100000, "submarine"),
    (0x080000, "sensor_fraud"),
    (0x020000, "mechanical_fraud"),
    (0x004000, "previous_leakage"),
    (0x040000, "previous_sensor_fraud"),
    (0x010000, "previous_mechanical_fraud"),
)


def _diehl_lfsr(data: bytes, key: int) -> bytes:
    if len(data) < 16:
        return b""
    key ^= int.from_bytes(data[2:6], "big")
    key ^= int.from_bytes(data[6:10], "big")
    key ^= int.from_bytes(data[10:14], "big")
    out = bytearray()
    for byte in data[15:]:
        for _ in range(8):
            bit = ((key >> 1) & 1) ^ ((key >> 2) & 1) ^ ((key >> 11) & 1) ^ ((key >> 31) & 1)
            key = ((key << 1) | bit) & 0xFFFFFFFF
        out.append(byte ^ (key & 0xFF))
    return bytes(out)


def _diehl_prios(data: bytes, *, ci: int | None = None):
    if len(data) < 20:
        return None
    if _manufacturer_code(int.from_bytes(data[2:4], "little")) not in _DIEHL_PRIOS_MANUFACTURERS:
        return None
    if data[1] not in (0x44, 0x46):
        return None
    if ci is None:
        ci = data[10]
    if ci not in range(0xA0, 0xA8) and ci != 0x20:
        return None
    for seed in (0x39BC8A10 ^ 0xE66D83F8, 0x51728910 ^ 0xE66D83F8):
        decoded = _diehl_lfsr(data, seed)
        if decoded[0] == 0x4B and (
            len(decoded) == 5 or (len(decoded) >= 11 and _record_time(decoded[9:11]) is not None)
        ):
            break
    else:
        return None
    combined = data[11:15] + decoded
    status = int.from_bytes(combined[0:3], "little")
    volume = int.from_bytes(combined[5:9], "little") / 1000
    history = int.from_bytes(combined[9:13], "little") / 1000 if len(combined) >= 13 else None
    target_date = None
    if len(combined) >= 15 and (parsed := _record_time(combined[13:15])):
        target_date = parsed[1]
    battery = ((status >> 8) & 0x1F) * 0.5
    transmit_period = 1 << ((status & 0x0F) + 2)
    alarms = [name for bit, name in _DIEHL_PRIOS_ALARMS if status & bit]
    measurements = [
        {"name": "volume_total", "unit": "m³", "value": volume},
        {"name": "battery_years", "unit": "y", "value": battery},
        {"name": "alarm_status", "unit": "flags", "value": status},
    ]
    if history is not None:
        measurements.append({"name": "volume_history", "unit": "m³", "value": history})
    record_values = [
        {
            "dif": "03",
            "vif": "6c",
            "data_hex": combined[0:3].hex(),
            "function": 0,
            "alarms": alarms,
            "transmit_period_s": transmit_period,
            "battery_years": battery,
        },
        {"dif": "04", "vif": "13", "data_hex": combined[5:9].hex(), "function": 0},
    ]
    if history is not None:
        record_values.append(
            {
                "dif": "44",
                "vif": "13",
                "data_hex": combined[9:13].hex(),
                "function": 0,
                "storage": 1,
            }
        )
    if target_date is not None:
        record_values.append(
            {
                "dif": "02",
                "vif": "6c",
                "data_hex": combined[13:15].hex(),
                "function": 0,
                "date": target_date,
            }
        )
    return {
        "obfuscated": True,
        "obfuscation": "diehl-prios-lfsr",
        "key_source": "default",
        "encrypted": False,
        "certainty": "measured",
        "alarms": alarms,
        "decoded_hex": combined.hex(),
        "records": record_values,
        "measurements": measurements,
    }


def meter(b, layout, *, mode="wmbus", dpt=None):
    """A damaged A continuation must not invalidate, or extend, the checked link."""
    if len(b) < 12 or b[0] < 9:
        return None
    length = b[0]
    if layout == "B":
        b = b[: length + 1]
        if not srd._format_b_good(b):
            return None
        data = b[:128][:-2] + b[128:][:-2]
    else:
        if not srd._mbus_good(b[:12]):
            return None
        data = b[:10]
        for i in range(0, length - 9, 16):
            n = min(length - 9 - i, 16) + 2
            at = 12 + 18 * (i // 16)
            block = b[at : at + n]
            if len(block) != n or not srd._mbus_good(block):
                b = b[:12]
                data = b[:10]
                break
            data += block[:-2]
        else:
            b = b[: length + 1 + 2 * (1 + (length - 9 + 15) // 16)]
    if layout == "A" and data[2:4] == b"\xff\x03":
        return listen_knx.link(data, dpt=dpt)
    maker = int.from_bytes(data[2:4], "little")
    address = data[4:8][::-1].hex()
    result = {
        "layout": "EN 13757-4 format " + layout,
        "length": length,
        "control": b[1],
        "manufacturer": maker,
        "address": address,
        "version": b[8],
        "medium": b[9],
        "parties": [
            {"scheme": "wmbus", "value": f"{maker}/{address}/{b[8]}/{b[9]}", "role": "device"}
        ],
        "complete": len(data) > 10 or length == 9,
    }
    _labels(result, maker, b[9])
    body = data[10:]
    if body:
        outer_ci = body[0]
        result["ci"] = outer_ci
        if mode == "mbus-n-b" and outer_ci in (0x20, 0xB4):
            if layout == "B" and "manufacturer_code" in result:
                wize = _wize_l6_l7(b[1], body, allow_data=True)
                if wize:
                    result.update(wize)
                    if not result.get("protected"):
                        result.update(body_hex=body[1:].hex(), frame_hex=b.hex())
                    return result
            if outer_ci == 0x20 and (prios := _diehl_prios(data, ci=outer_ci)):
                result.update(prios)
                result.update(body_hex=body[1:].hex(), frame_hex=b.hex())
                return result
            result.update(protected=True, type="link header only")
            return result
        if outer_ci in (0x8C, 0x8D, 0x8E, 0x8F):
            unwrapped = srd.mbus_ell(body)
            if unwrapped is None:
                result.update(protected=True, type="link header only")
                return result
            inner, meta = unwrapped
            result["link_ci"] = outer_ci
            extended = {
                key: value
                for key, value in meta.items()
                if key not in ("link_ci", "protected", "encrypted", "type")
            }
            if extended:
                result["extended_link"] = extended
            if meta.get("protected"):
                result.update({key: value for key, value in meta.items() if key != "link_ci"})
                return result
            if not inner:
                result.update(protected=True, type="link header only")
                return result
            body = inner
            result["ci"] = body[0]
        ci = body[0]
        if ci in range(0xA0, 0xA8) or (ci == 0x20 and mode != "mbus-n-b"):
            if prios := _diehl_prios(data, ci=ci):
                result.update(prios)
                result.update(body_hex=body[1:].hex(), frame_hex=b.hex())
                return result
            result.update(protected=True, type="link and manufacturer header only")
            return result
        if ci in (0x86, 0x90):
            result.update(protected=True, type="link header only")
            if ci == 0x90 and len(body) >= 3:
                result["extended_link"] = {"control": body[1], "access": body[2]}
            return result
        if ci in (0x72, 0x73, 0x7A, 0x7B):
            header = srd.mbus_tpl(data, body)
            if header is None:
                result.update(protected=True, type="link header only")
                return result
            for key in ("access", "status", "configuration", "security_mode"):
                result[key] = header[key]
            if "device" in header:
                result.update(
                    device=header["device"],
                    device_manufacturer=header["device_manufacturer"],
                    device_version=header["device_version"],
                    device_medium=header["device_medium"],
                )
                _labels(result, header["device_manufacturer"], header["device_medium"], "device_")
            content = header["content"]
            security_mode = header["security_mode"]
            if security_mode:
                if security_mode == 5:
                    decrypted = srd.mbus_default_decrypt(content, header["iv"], header["blocks"])
                    if decrypted:
                        plain, _key_name = decrypted
                        result["key_source"] = "default"
                        content = plain[2:] if plain[:2] == b"\x2f\x2f" else plain
                    elif content[:2] == b"\x2f\x2f":
                        content = content[2:]
                    else:
                        result.update(
                            protected=True,
                            encrypted=True,
                            type="link and transport header only",
                        )
                        return result
                else:
                    result.update(
                        protected=True,
                        encrypted=True,
                        type="link and transport header only",
                    )
                    return result
            format_key = (
                header.get("device_manufacturer", maker),
                header.get("device_version", b[8]),
                header.get("device_medium", b[9]),
            )
            result["body_hex"] = content.hex()
            if ci in (0x72, 0x7A):
                result.update(records(content, format_key=format_key))
            else:
                if len(content) >= 4:
                    signature = int.from_bytes(content[:2], "little")
                    data_crc = int.from_bytes(content[2:4], "little")
                    result["compact"] = {"format_signature": signature, "data_crc": data_crc}
                    entries = _COMPACT_FORMATS.get((*format_key, signature))
                    if entries and (decoded := _decode_compact(entries, content[4:], data_crc)):
                        result.update(decoded)
            result["frame_hex"] = b.hex()
            return result
        if ci == 0x78:
            content = body[1:]
            result["body_hex"] = content.hex()
            result.update(records(content, format_key=(maker, b[8], b[9])))
            result["frame_hex"] = b.hex()
            return result
        if ci == 0x79:
            content = body[1:]
            result["body_hex"] = content.hex()
            if len(content) >= 4:
                signature = int.from_bytes(content[:2], "little")
                data_crc = int.from_bytes(content[2:4], "little")
                result["compact"] = {"format_signature": signature, "data_crc": data_crc}
                entries = _COMPACT_FORMATS.get((maker, b[8], b[9], signature))
                if entries and (decoded := _decode_compact(entries, content[4:], data_crc)):
                    result.update(decoded)
            result["frame_hex"] = b.hex()
            return result
        body = body[1:]
        result["body_hex"] = body.hex()
    result["frame_hex"] = b.hex()
    return result


def parse_frame(raw: bytes, *, mode="wmbus") -> dict | None:
    """Read one complete CRC-checked EN 13757-4 wire frame, without padding."""
    if mode not in ("wmbus", "mbus-2400", "mbus-n-b") or not 12 <= len(raw) <= 290:
        return None
    if len(raw) == raw[0] + 1:
        layout = "B"
    elif raw[0] >= 9 and len(raw) == raw[0] + 3 + 2 * ((raw[0] - 9 + 15) // 16):
        layout = "A"
    else:
        return None
    if layout == "A" and raw[2:4] == b"\xff\x03":
        return None  # KNX uses this link envelope but is not a meter telegram.
    item = meter(raw, layout, mode=mode)
    if item and item.get("complete"):
        return item
    return None


_WIZE_WIDTH = 2050


def _wize_l6_l7(control: int, body: bytes, *, allow_data: bool) -> dict | None:
    """Read the checked Wize exchange envelope, never a protected L7 payload."""
    # CI (1), L6 header (5), L7, L6 footer (8). LDlib pads its code
    # blocks outside the length/CRC boundary, not inside an L7 payload.
    if control in (0x46, 0x06):
        if len(body) != (18 if control == 0x46 else 23):
            return None
    elif not allow_data or control not in (0x44, 0x54) or len(body) <= 14:
        return None
    if body[0] != 0x20 or body[1] >> 4 != 3:
        return None
    app = body[5]
    if control in (0x46, 0x06) and app != 0x02:
        return None
    key_id = body[1] & 0x0F
    common = {
        "frame_type": _WIZE_CONTROL[control],
        "wize_version": 1,
        "key_id": key_id,
        "network_id": body[2],
        "counter": int.from_bytes(body[3:5], "big"),
        "l6_app": app,
        "certainty": "measured",
    }
    if key_id != 0:
        return {
            **common,
            "protected": True,
            "encrypted": True,
            "type": "link and presentation header only",
        }
    l7 = body[6:-8]
    footer = body[-8:]
    if control == 0x46:
        return {
            **common,
            "downlink_channel": l7[0],
            "downlink_modulation": l7[1],
            "ping_rx_delay": l7[2],
            "ping_rx_length": l7[3],
            "timestamp": int.from_bytes(footer[4:6], "big"),
        }
    if control == 0x06:
        return {
            **common,
            "concentrator_id": l7[:6].hex(),
            "modem_id": l7[6],
            "rssi_upstream": l7[7],
            "rssi_downstream": l7[8],
            "epoch": int.from_bytes(footer[:4], "big"),
            "tx_freq_offset": int.from_bytes(footer[4:6], "big", signed=True),
        }
    # There is no common vendor-specific meter reading layout.
    return {**common, "timestamp": int.from_bytes(footer[4:6], "big"), "l7_hex": l7.hex()}


def parse_wize_frame(raw: bytes) -> dict | None:
    """Parse one CRC-8-checked Wize LD1200 frame (`[len, payload..., crc8]`)."""
    if len(raw) < 12 or raw[0] not in telemetry.BLOCKS or len(raw) != raw[0] + 2:
        return None
    if crc8(raw[:-1], 0x87, 0) ^ 0xFF != raw[-1]:
        return None
    fields: dict = {"length": raw[0], "layout": "length, joined LDPC data, CRC-8"}
    control, ci = raw[1], raw[10]
    maker = int.from_bytes(raw[2:4], "little")
    valid_maker = _manufacturer_code(maker) is not None
    if ci in (0x20, 0xB4, 0x86) or ci in srd.MBUS_PROTECTED_CI:
        wize = _wize_l6_l7(control, raw[10:-1], allow_data=True) if valid_maker else None
        if not wize:
            # A plausible privacy marker must not fall through to raw retention,
            # even when the rest of the link or presentation header is unknown.
            return {**fields, "protected": True, "type": "link header only"}
        fields.update(wize)
        if wize.get("protected"):
            return fields
    if valid_maker and (control == 0x44 or "frame_type" in fields):
        address = raw[4:8][::-1].hex()
        value = f"{maker}/{address}/{raw[8]}/{raw[9]}"
        fields["parties"] = [{"scheme": "wize", "role": "device", "value": value}]
        _labels(fields, maker, raw[9])
    return {**fields, "frame_hex": raw.hex(), "body_hex": raw[1:-1].hex()}


def _wize_frames(iq, rate):
    for burst in bursts(iq, rate, "wize-ld1200"):
        if not 0.405 <= burst.seconds <= 0.53:
            continue
        candidates = (
            bits[at : at + telemetry.MASK.size]
            for bits in telemetry._sample(burst.iq, rate, _WIZE_WIDTH)
            for at in telemetry._match(bits, telemetry.CHANGES, 4)
        )
        for symbols in candidates:
            if data := telemetry._wize_data(symbols):
                yield burst.start_s, data
                break


def _wize(iq, rate):
    if rate <= 2 * _WIZE_WIDTH or len(iq) < 0.405 * rate:
        return
    # Keep existing onsets and off-centre packets. A neighbour or broadband
    # noise can extend the envelope, so also gate on the Wize passband.
    found = list(_wize_frames(iq, rate))
    taps = signal.firwin(129, _WIZE_WIDTH, fs=rate).astype(np.float32)
    narrow = signal.oaconvolve(iq, taps, mode="same")
    for start, data in _wize_frames(narrow, rate):
        # Two separate transmissions are at least one frame (405 ms) apart.
        if not any(data == prior and abs(start - at) < 0.2 for at, prior in found):
            found.append((start, data))
    yield from sorted(found)


def read(iq, rate, mode, *, dpt=None, context=None):
    if mode not in MODES:
        raise ValueError("unknown meter")
    if mode == "wize-ld1200":
        # The LDPC code, CRC-8 and fixed frame layout are counted
        # conservatively as 48 effective bits over every sample phase.
        certainty = label(
            context,
            seconds=len(iq) / rate,
            bits=48.0,
            trials_per_second=1_000_000.0,
        )
        for delay, b in _wize(iq, rate):
            fields = parse_wize_frame(b)
            if fields is not None:
                if not fields.get("protected") and not fields.get("encrypted"):
                    fields["certainty"] = certainty
                yield delay, "LDPC and CRC-8", fields
        return
    if mode == "zigbee-subghz":
        for burst in bursts(iq, rate, mode):
            spec = next(m for m in srd.MODES if m.type == mode)
            # Relative tuning. The detector checks offsets from a grid point.
            grid = srd.ZIGBEE_CHANNELS[0][0]
            for frame, baud in srd._sun_fsk(burst, rate, grid, spec):
                yield (
                    max(0.0, burst.start_s - burst.lead_s + frame.onset / baud),
                    "PSDU CRC-16/KERMIT",
                    {
                        "type": "SUN-FSK PHY header",
                        **listen_sun.header(frame.wire),
                        "symbol_rate": baud,
                        "psdu_bytes": frame.size,
                        "fcs_bytes": 2,
                        "whitened": True,
                        "coded": False,
                    },
                )
        return
    for delay, item in _links(iq, rate, "wmbus" if mode == "knx-rf" else mode, dpt=dpt):
        if mode == "knx-rf" and item.get("network") != "knx-rf":
            continue
        yield (
            delay,
            "EN 13757 CRC-16" if item["complete"] else "EN 13757 link CRC-16 only",
            item,
        )


def _links(iq, rate, mode, *, dpt=None):
    candidates = frames(iq, rate, mode)
    if mode == "wmbus":
        # Each clock and phase can see several transmissions in one burst.
        candidates = sorted(candidates, key=lambda row: row[0])
    latest = {}
    found = []
    for delay, frame, baud in candidates:
        layout = frame.layout if mode == "wmbus" else frame.mode
        item = meter(frame.wire, layout, mode=mode, dpt=dpt)
        if not item:
            continue
        if item.get("network") == "knx-rf" and frame.mode != "S":
            continue
        item.update(variant=frame.mode, symbol_rate=baud)
        if mode != "wmbus":
            yield delay, item
            continue
        # Two phases can recover the same link with different continuations.
        # Prefer full CRCs, keeping later repeats of the same packet separate.
        key = frame.mode, layout, frame.wire[:12]
        index = latest.get(key)
        if index is not None and delay - found[index][0] < 2 / baud:
            if item["complete"] and not found[index][1]["complete"]:
                found[index] = delay, item
        else:
            latest[key] = len(found)
            found.append((delay, item))
    yield from found
