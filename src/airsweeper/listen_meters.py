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
from airsweeper.framing import crc8
from airsweeper.listen_srd import bursts, frames

NAME = "listen_meters"
VERSION = 7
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
        return _VIF_FB.get(ext)
    if 0x40 <= ext < 0x50:
        return "voltage", "V", ext % 16 - 9
    if 0x50 <= ext < 0x60:
        return "current", "A", ext % 16 - 12
    if 0x6C <= ext <= 0x6F:
        return "battery_operating_time", ("h", "d", "month", "year")[ext % 4], 0
    if 0x24 <= ext <= 0x27:
        return "storage_interval", _TIME_UNITS[ext % 4], 0
    return None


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


def records(body):
    values = []
    readings = []
    pos = 0
    while pos < len(body):
        first = pos
        dif = body[pos]
        pos += 1
        if dif == 47:
            continue
        code = dif & 15
        if code == 15:
            break
        while body[pos - 1] & 128 and pos < len(body):
            pos += 1
        if pos == len(body):
            break
        marker = pos
        header = body[pos]
        vif = header & 0x7F
        pos += 1
        custom_unit = None
        if header == 0x7C:
            if pos == len(body) or (end := pos + 1 + body[pos]) > len(body):
                break
            custom_unit = _ascii(body[pos + 1 : end])
            pos = end
            extensions = b""
        else:
            while body[pos - 1] & 128 and pos < len(body):
                pos += 1
            if body[pos - 1] & 128 or vif == 0x7C:
                break
            extensions = body[marker + 1 : pos]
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
        entry = {
            "dif": body[first:marker].hex(),
            "vif": body[marker:vif_end].hex(),
            "data_hex": data.hex(),
            "function": dif >> 4 & 3,
        }
        if lvar is not None:
            entry["lvar"] = lvar
        storage, tariff, subunit = (dif >> 6) & 1, 0, 0
        for i, dife in enumerate(body[first + 1 : marker]):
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
        values.append(entry)
        pos += n
        primary = None
        if header in (0xFB, 0xFD) and extensions:
            primary = extensions[0] & 0x7F
            extensions = extensions[1:]
        # Positive and negative accumulation leave the unit intact. Do not
        # infer values through other modifiers or vendor-specific extensions.
        if any(ext & 0x7F not in (0x3B, 0x3C) for ext in extensions):
            continue
        if (
            (vif == 0x6C and code == 2)
            or (vif == 0x6D and code == 4)
            or (header == 0xFD and primary in (0x30, 0x70) and code in (2, 4))
        ):
            if decoded := _record_time(data):
                entry[decoded[0]] = decoded[1]
            continue
        if header == 0xFD and lvar is not None and lvar < 0xC0 and primary in _VIF_FD_TEXT:
            if text := _ascii(data):
                entry[_VIF_FD_TEXT[primary]] = text
            continue
        unit = _unit(vif) if primary is None else _extended_unit(header, primary)
        if unit is None or (value := _number(code, lvar, data)) is None:
            continue
        name, label, exponent = unit
        value *= 10**exponent
        if math.isfinite(value):
            readings.append({"name": f"{name}_{len(values)}", "unit": label, "value": value})
    return {"records": values, "measurements": readings}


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
        ci = result["ci"] = body[0]
        if mode == "mbus-n-b" and ci in (0x20, 0xB4):
            # Only the checked format B installation exchanges are identifiable
            # here. In particular, C=0x44/CI=0x20 is ambiguous with PRIOS.
            if layout == "B" and "manufacturer_code" in result:
                wize = _wize_l6_l7(b[1], body, allow_data=False)
                if wize:
                    result.update(wize)
                    if not result.get("protected"):
                        result.update(body_hex=body[1:].hex(), frame_hex=b.hex())
                    return result
            result.update(protected=True, type="link header only")
            return result
        if ci in srd.MBUS_PROTECTED_CI or ci == 0x86:
            result.update(protected=True, type="link header only")
            # Only the documented outer ELL control/access bytes. Do not
            # follow the payload or try to decide whether it can be opened.
            if len(body) >= {0x8C: 3, 0x8D: 9, 0x8E: 11}.get(ci, 256):
                result["extended_link"] = {"control": body[1], "access": body[2]}
            return result
        if ci in (0x72, 0x73, 0x7A, 0x7B):
            at = 9 if ci in (0x72, 0x73) else 1
            if len(body) < at + 4:
                return None
            result.update(
                access=body[at],
                status=body[at + 1],
                configuration=int.from_bytes(body[at + 2 : at + 4], "little"),
                security_mode=body[at + 3] & 31,
            )
            if at == 9:
                result.update(
                    device=body[1:5][::-1].hex(),
                    device_manufacturer=int.from_bytes(body[5:7], "little"),
                    device_version=body[7],
                    device_medium=body[8],
                )
                _labels(result, result["device_manufacturer"], body[8], "device_")
            if result["security_mode"]:
                result["type"] = "link and transport header only"
                return result
            body = body[at + 4 :]
        else:
            body = body[1:]
        result["body_hex"] = body.hex()
        if ci in (0x72, 0x7A, 0x78):
            result.update(records(body))
        elif ci in (0x73, 0x7B) and len(body) >= 4:
            # A compact telegram carries values, not DIF/VIF descriptors.
            # Without the matching format record it cannot establish readings.
            result["compact"] = {
                "format_signature": int.from_bytes(body[:2], "little"),
                "data_crc": int.from_bytes(body[2:4], "little"),
            }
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


def read(iq, rate, mode, *, dpt=None):
    if mode not in MODES:
        raise ValueError("unknown meter")
    if mode == "wize-ld1200":
        for delay, b in _wize(iq, rate):
            fields = parse_wize_frame(b)
            if fields is not None:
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
