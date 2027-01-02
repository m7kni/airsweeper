"""Public legacy and extended LE 1M advertisements (Bluetooth Core 5.4).

Sections 2.1, 2.3, 3.1 and 3.2 specify PHY, advertising PDUs, extended
advertising headers, CRC-24 and channel whitening; the Bluetooth Core
Specification Supplement (CSS) Part A specifies AD structures. Clear Flags,
Appearance, Service Data (BTHome, Xiaomi MiBeacon, ATC/pvvx, SwitchBot and
Eddystone) and Manufacturer Data (RuuviTag, Govee, Inkbird, ThermoPro and
iBeacon) are decoded. Encrypted Advertising Data (AD type 0x31) and encrypted
sensor payloads keep their clear outer fields and are never decoded or kept as
raw ciphertext.

A recording-level noise bound promotes a verified advertisement to decoded only
when the whole recording's false-pass probability stays below one in a million.
"""

import contextlib
import math
import struct
from uuid import UUID

import numpy as np
from scipy import ndimage

from airsweeper.channel import _to_rate
from airsweeper.detectors.ble_adv import _CHANNELS, _PREFIX, _RATE, _matches
from airsweeper.listen_noise import label

NAME = "ble-adv"
VERSION = 4
MODES = ("ble-adv",)
RATE = 4_000_000
_MAX_BIAS_RAD = 0.75
_PDU_TYPES = {
    0: "ADV_IND",
    2: "ADV_NONCONN_IND",
    4: "SCAN_RSP",
    6: "ADV_SCAN_IND",
    7: "ADV_EXT_IND",
}
_UUID_WIDTHS = {2: 2, 3: 2, 4: 4, 5: 4, 6: 16, 7: 16}
_SERVICE_DATA_WIDTHS = {0x16: 2, 0x20: 4, 0x21: 16}
_MAX_PDU_BYTES = 2 + 255 + 3
_MAX_BITS = 8 * _MAX_PDU_BYTES
_MAX_BLOCKS = 280  # 8 us blocks at 2 MS/s
_INKBIRD_NAMES = {
    "sps",
    "tps",
    "ith-11-b",
    "ith-13-b",
    "ith-21-b",
    "ibs-p02b",
    "ink@iam-t1",
    "ink@iam-t2",
}
_EDDYSTONE_SCHEMES = {
    0x00: "http://www.",
    0x01: "https://www.",
    0x02: "http://",
    0x03: "https://",
}
_EDDYSTONE_EXPANSIONS = {
    0x00: ".com/",
    0x01: ".org/",
    0x02: ".edu/",
    0x03: ".net/",
    0x04: ".info/",
    0x05: ".biz/",
    0x06: ".gov/",
    0x07: ".com",
    0x08: ".org",
    0x09: ".edu",
    0x0A: ".net",
    0x0B: ".info",
    0x0C: ".biz",
    0x0D: ".gov",
}
_BTHOME_NUMERIC = {
    0x00: ("packet_id", 1, False, 1, None),
    0x01: ("battery_pct", 1, False, 1, "%"),
    0x02: ("temperature_C", 2, True, 0.01, "°C"),
    0x03: ("humidity", 2, False, 0.01, "%"),
    0x04: ("pressure_hPa", 3, False, 0.01, "hPa"),
    0x05: ("illuminance_lux", 3, False, 0.01, "lx"),
    0x06: ("mass_kg", 2, False, 0.01, "kg"),
    0x07: ("mass_lb", 2, False, 0.01, "lb"),
    0x08: ("dewpoint_C", 2, True, 0.01, "°C"),
    0x09: ("count", 1, False, 1, "count"),
    0x0A: ("energy_kWh", 3, False, 0.001, "kWh"),
    0x0B: ("power_W", 3, False, 0.01, "W"),
    0x0C: ("voltage_V", 2, False, 0.001, "V"),
    0x0D: ("pm2_5_ug_m3", 2, False, 1, "µg/m³"),
    0x0E: ("pm10_ug_m3", 2, False, 1, "µg/m³"),
    0x12: ("co2_ppm", 2, False, 1, "ppm"),
    0x13: ("tvoc_ug_m3", 2, False, 1, "µg/m³"),
    0x14: ("moisture", 2, False, 0.01, "%"),
    0x2E: ("humidity", 1, False, 1, "%"),
    0x2F: ("moisture", 1, False, 1, "%"),
    0x3D: ("count", 2, False, 1, "count"),
    0x3E: ("count", 4, False, 1, "count"),
    0x3F: ("rotation_deg", 2, True, 0.1, "°"),
    0x40: ("distance_mm", 2, False, 1, "mm"),
    0x41: ("distance_m", 2, False, 0.1, "m"),
    0x42: ("duration_s", 3, False, 0.001, "s"),
    0x43: ("current_A", 2, False, 0.001, "A"),
    0x44: ("speed_m_s", 2, False, 0.01, "m/s"),
    0x45: ("temperature_C", 2, True, 0.1, "°C"),
    0x46: ("uv_index", 1, False, 0.1, "UV index"),
    0x47: ("volume_L", 2, False, 0.1, "L"),
    0x48: ("volume_mL", 2, False, 1, "mL"),
    0x49: ("volume_flow_m3_h", 2, False, 0.001, "m³/h"),
    0x4A: ("voltage_V", 2, False, 0.1, "V"),
    0x4B: ("gas_m3", 3, False, 0.001, "m³"),
    0x4C: ("gas_m3", 4, False, 0.001, "m³"),
    0x4D: ("energy_kWh", 4, False, 0.001, "kWh"),
    0x4E: ("volume_L", 4, False, 0.001, "L"),
    0x4F: ("water_L", 4, False, 0.001, "L"),
    0x51: ("acceleration_m_s2", 2, False, 0.001, "m/s²"),
    0x52: ("gyroscope_deg_s", 2, False, 0.001, "°/s"),
    0x55: ("volume_storage_L", 4, False, 0.001, "L"),
    0x56: ("conductivity_uS_cm", 2, False, 1, "µS/cm"),
    0x57: ("temperature_C", 1, True, 1, "°C"),
    0x58: ("temperature_C", 1, True, 0.35, "°C"),
    0x59: ("count", 1, True, 1, "count"),
    0x5A: ("count", 2, True, 1, "count"),
    0x5B: ("count", 4, True, 1, "count"),
    0x5C: ("power_W", 4, True, 0.01, "W"),
    0x5D: ("current_A", 2, True, 0.001, "A"),
    0x5E: ("direction_deg", 2, False, 0.01, "°"),
    0x5F: ("precipitation_mm", 2, False, 0.1, "mm"),
    0x60: ("bthome_channel", 1, False, 1, None),
    0x61: ("rotational_speed_rpm", 2, False, 1, "rpm"),
    0x62: ("speed_m_s", 4, True, 0.000001, "m/s"),
    0x63: ("acceleration_m_s2", 4, True, 0.000001, "m/s²"),
    0x64: ("light_level", 1, False, 1, None),
    0x65: ("settings_revision", 1, False, 1, None),
    0x66: ("frequency_Hz", 2, False, 0.01, "Hz"),
    0x67: ("progress_pct", 1, False, 1, "%"),
}
_BTHOME_BINARY = {
    0x0F: "generic_boolean",
    0x10: "power",
    0x11: "opening",
    0x15: "battery_low",
    0x16: "battery_charging",
    0x17: "carbon_monoxide",
    0x18: "cold",
    0x19: "connectivity",
    0x1A: "door",
    0x1B: "garage_door",
    0x1C: "gas",
    0x1D: "heat",
    0x1E: "light",
    0x1F: "lock",
    0x20: "moisture_wet",
    0x21: "motion",
    0x22: "moving",
    0x23: "occupancy",
    0x24: "plug",
    0x25: "presence",
    0x26: "problem",
    0x27: "running",
    0x28: "safety",
    0x29: "smoke",
    0x2A: "sound",
    0x2B: "tamper",
    0x2C: "vibration",
    0x2D: "window",
}


def _mac_hex(raw: bytes, *, reverse: bool = False) -> str:
    value = raw[::-1] if reverse else raw
    return ":".join(f"{byte:02x}" for byte in value)


def _add_party(row: dict, value: str, role: str = "device") -> None:
    if not value:
        return
    parties = row.setdefault("parties", [])
    if any(item.get("value") == value for item in parties):
        return
    parties.append({"scheme": "ble-addr", "role": role, "value": value})


def _measure(row: dict, name: str, value: float, unit: str) -> None:
    if type(value) is float:
        value = round(value, 6)
    if name in row and row[name] == value:
        return
    base = name
    index = 2
    while name in row:
        name = f"{base}_{index}"
        index += 1
    row[name] = value
    row.setdefault("measurements", []).append({"name": name, "value": value, "unit": unit})


def _local_name(body: bytes) -> str | None:
    if not body:
        return None
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
        return None
    return text


def _packet(bits, channel):
    # The reflected register starts with the seven bits in reverse order.
    if len(bits) < 16:
        return None
    state = 0x40 | channel
    plain = np.empty(len(bits), np.uint8)
    for i, bit in enumerate(bits):
        low = state & 1
        plain[i] = int(bit) ^ low
        state = (state >> 1) ^ (0x44 if low else 0)
    raw = np.packbits(plain, bitorder="little").tobytes()
    kind = raw[0] & 0x0F
    pdu = _PDU_TYPES.get(kind)
    size = raw[1]
    reserved = 0x90 if kind in (0, 7) else 0xB0  # ChSel is defined on ADV_IND and ADV_EXT_IND.
    if pdu is None or raw[0] & reserved:
        return None
    if kind == 7:
        if not 1 <= size <= 255:
            return None
    elif not 6 <= size <= 37:
        return None
    stop = 2 + size
    if len(plain) < 8 * (stop + 3):
        return None
    crc = 0xAAAAAA  # bit reversal of 0x555555 (CRC sent MSB first)
    for bit in plain[: 8 * stop]:
        carry = (crc ^ int(bit)) & 1
        crc = (crc >> 1) ^ (0xDA6000 if carry else 0)
    if crc != int.from_bytes(raw[stop : stop + 3], "little"):
        return None
    return pdu, kind, raw[: stop + 3]


def _extended_header(payload: bytes, row: dict) -> tuple[bytes | None, bytes]:
    if not payload:
        return None, b""
    ext_len = payload[0] & 0x3F
    row["adv_mode"] = payload[0] >> 6
    if 1 + ext_len > len(payload):
        return None, b""
    header = payload[1 : 1 + ext_len]
    adva = None
    at = 0
    if header:
        flags = header[0]
        at = 1
        if flags & 0x01:
            if at + 6 > len(header):
                return None, b""
            adva = header[at : at + 6]
            at += 6
        if flags & 0x02:
            if at + 6 > len(header):
                return None, b""
            row["target_address"] = _mac_hex(header[at : at + 6], reverse=True)
            at += 6
        if flags & 0x04:
            if at + 1 > len(header):
                return None, b""
            row["cte_info"] = header[at]
            at += 1
        if flags & 0x08:
            if at + 2 > len(header):
                return None, b""
            adi = int.from_bytes(header[at : at + 2], "little")
            row["adi"] = adi
            row["did"] = adi & 0xFFF
            row["sid"] = adi >> 12
            at += 2
        if flags & 0x10:
            if at + 3 > len(header):
                return None, b""
            row["aux_ptr"] = header[at : at + 3].hex()
            at += 3
        if flags & 0x20:
            if at + 18 > len(header):
                return None, b""
            row["sync_info"] = header[at : at + 18].hex()
            at += 18
        if flags & 0x40:
            if at + 1 > len(header):
                return None, b""
            row.setdefault("tx_power_dbm", int.from_bytes(header[at : at + 1], "big", signed=True))
            at += 1
    return adva, payload[1 + ext_len :]


def _parse_bthome_objects(row: dict, payload: bytes) -> None:
    pos = 0
    while pos < len(payload):
        oid = payload[pos]
        pos += 1
        if oid in (0x53, 0x54):
            if pos >= len(payload):
                return
            length = payload[pos]
            pos += 1
            if pos + length > len(payload):
                return
            chunk = payload[pos : pos + length]
            pos += length
            if oid == 0x53:
                with contextlib.suppress(UnicodeDecodeError):
                    row["text"] = chunk.decode("utf-8")
            else:
                row["raw_data"] = chunk.hex()
            continue
        if oid == 0x3A:
            if pos >= len(payload):
                return
            event = payload[pos]
            pos += 1
            names = {
                1: "press",
                2: "double_press",
                3: "triple_press",
                4: "long_press",
                5: "long_double_press",
                6: "long_triple_press",
                0x80: "hold_press",
                0x81: "hold_release",
            }
            if event in names:
                row["button"] = names[event]
            continue
        if oid == 0x3C:
            if pos >= len(payload):
                return
            event = payload[pos]
            pos += 1
            steps = None
            if event in (1, 2):
                if pos >= len(payload):
                    return
                steps = payload[pos]
                pos += 1
            if event == 1:
                row["dimmer"] = f"rotate_left_{steps}" if steps is not None else "rotate_left"
            elif event == 2:
                row["dimmer"] = f"rotate_right_{steps}" if steps is not None else "rotate_right"
            continue
        if oid == 0x3B:
            if pos >= len(payload):
                return
            arglen = payload[pos] & 0x1F
            pos += 1
            if pos >= len(payload):
                return
            opcode = payload[pos]
            pos += 1
            pos = min(len(payload), pos + arglen)
            names = {0: "off", 1: "on", 2: "toggle", 3: "step_up", 4: "step_down"}
            if opcode in names:
                row["command"] = names[opcode]
            continue
        if oid in _BTHOME_BINARY:
            if pos >= len(payload):
                return
            row[_BTHOME_BINARY[oid]] = bool(payload[pos])
            pos += 1
            continue
        if oid == 0xF0:
            if pos + 2 > len(payload):
                return
            row["device_type_id"] = int.from_bytes(payload[pos : pos + 2], "little")
            pos += 2
            continue
        if oid == 0xF1:
            if pos + 4 > len(payload):
                return
            row["firmware_version"] = int.from_bytes(payload[pos : pos + 4], "little")
            pos += 4
            continue
        if oid == 0xF2:
            if pos + 3 > len(payload):
                return
            row["firmware_version"] = int.from_bytes(payload[pos : pos + 3], "little")
            pos += 3
            continue
        if oid == 0x50:
            if pos + 4 > len(payload):
                return
            row["timestamp"] = int.from_bytes(payload[pos : pos + 4], "little")
            pos += 4
            continue
        spec = _BTHOME_NUMERIC.get(oid)
        if spec is None:
            return
        name, length, signed, factor, unit = spec
        if pos + length > len(payload):
            return
        raw = payload[pos : pos + length]
        pos += length
        value = int.from_bytes(raw, "little", signed=signed)
        if factor != 1:
            value = round(value * factor, 6)
        if unit is None:
            row[name] = value
        else:
            _measure(row, name, value, unit)


def _decode_bthome(row: dict, data: bytes) -> bool | None:
    if not data:
        return None
    info = data[0]
    if (info >> 5) & 7 != 2:
        return None
    encrypted = bool(info & 1)
    at = 1
    if info & 0x02:
        if len(data) < 7:
            return None
        mac = _mac_hex(data[1:7], reverse=True)
        row["mac"] = mac
        _add_party(row, mac)
        at = 7
    if encrypted:
        return True
    _parse_bthome_objects(row, data[at:])
    return False


def _decode_xiaomi_object(row: dict, otype: int, obj: bytes) -> None:
    if otype == 0x1004 and len(obj) == 2:
        _measure(row, "temperature_C", int.from_bytes(obj, "little", signed=True) / 10, "°C")
    elif otype == 0x1005 and len(obj) == 2:
        row["power"] = bool(obj[0])
        _measure(row, "temperature_C", int.from_bytes(obj[1:2], "big", signed=True), "°C")
    elif otype == 0x1006 and len(obj) == 2:
        _measure(row, "humidity", int.from_bytes(obj, "little") / 10, "%")
    elif otype == 0x1007 and len(obj) == 3:
        _measure(row, "illuminance_lux", int.from_bytes(obj, "little"), "lx")
    elif otype == 0x1008 and obj:
        _measure(row, "moisture", obj[0], "%")
    elif otype == 0x1009 and len(obj) == 2:
        _measure(row, "conductivity_uS_cm", int.from_bytes(obj, "little"), "µS/cm")
    elif otype == 0x100A and obj:
        _measure(row, "battery_pct", obj[0], "%")
        row["voltage_V"] = round(2.2 + 0.9 * obj[0] / 100, 3)
    elif otype == 0x100D and len(obj) == 4:
        _measure(row, "temperature_C", int.from_bytes(obj[:2], "little", signed=True) / 10, "°C")
        _measure(row, "humidity", int.from_bytes(obj[2:], "little") / 10, "%")
    elif otype == 0x1010 and len(obj) == 2:
        _measure(row, "formaldehyde_mg_m3", int.from_bytes(obj, "little") / 100, "mg/m³")
    elif otype == 0x000A and len(obj) == 2:
        _measure(row, "temperature_C", int.from_bytes(obj, "little", signed=True) / 100, "°C")
    elif otype == 0x4801 and len(obj) == 4:
        _measure(row, "temperature_C", struct.unpack("<f", obj)[0], "°C")
    elif otype == 0x4802 and len(obj) == 1:
        _measure(row, "humidity", obj[0], "%")
    elif otype == 0x4803 and len(obj) == 1:
        _measure(row, "battery_pct", obj[0], "%")
    elif otype == 0x4805 and len(obj) == 4:
        _measure(row, "illuminance_lux", struct.unpack("<f", obj)[0], "lx")
    elif otype == 0x4808 and len(obj) == 4:
        _measure(row, "humidity", struct.unpack("<f", obj)[0], "%")
    elif otype == 0x4C01 and len(obj) == 4:
        _measure(row, "temperature_C", struct.unpack("<f", obj)[0], "°C")
    elif otype == 0x4C02 and len(obj) == 1:
        _measure(row, "humidity", obj[0], "%")
    elif otype == 0x4C03 and len(obj) == 1:
        _measure(row, "battery_pct", obj[0], "%")
    elif otype == 0x4C08 and len(obj) == 4:
        _measure(row, "humidity", struct.unpack("<f", obj)[0], "%")
    elif otype == 0x4C1D and len(obj) == 2:
        _measure(row, "co2_ppm", int.from_bytes(obj, "little"), "ppm")


def _decode_mibeacon(row: dict, data: bytes) -> bool | None:
    if len(data) < 5:
        return None
    frame_control = int.from_bytes(data[:2], "little")
    if (frame_control >> 7) & 1:
        return None
    if frame_control >> 12 < 2:
        return None
    encrypted = bool((frame_control >> 3) & 1)
    object_include = bool((frame_control >> 6) & 1)
    cap_include = bool((frame_control >> 5) & 1)
    mac_include = bool((frame_control >> 4) & 1)
    row["frame_control"] = frame_control
    row["product_id"] = int.from_bytes(data[2:4], "little")
    row["frame_counter"] = data[4]
    at = 5
    if mac_include:
        if at + 6 > len(data):
            return None
        mac = _mac_hex(data[at : at + 6], reverse=True)
        row["mac"] = mac
        _add_party(row, mac)
        at += 6
    if cap_include:
        if at + 1 > len(data):
            return None
        capability = data[at]
        row["capability"] = capability
        at += 1
        if capability & 0x20:
            if at + 1 > len(data):
                return None
            row["io_capability"] = data[at]
            at += 1
    if not object_include:
        return False
    if encrypted:
        return True
    payload = data[at:]
    pos = 0
    while pos + 3 <= len(payload):
        otype = int.from_bytes(payload[pos : pos + 2], "little")
        length = payload[pos + 2]
        start = pos + 3
        if start + length > len(payload):
            break
        _decode_xiaomi_object(row, otype, payload[start : start + length])
        pos = start + length
    return False


def _decode_atc(row: dict, data: bytes) -> bool | None:
    size = len(data)
    if size in (8, 11):
        return True
    if size == 13:
        mac = _mac_hex(data[:6])
        row["mac"] = mac
        _add_party(row, mac)
        _measure(row, "temperature_C", int.from_bytes(data[6:8], "big", signed=True) / 10, "°C")
        _measure(row, "humidity", data[8], "%")
        _measure(row, "battery_pct", data[9], "%")
        voltage = int.from_bytes(data[10:12], "big")
        _measure(row, "battery_mv", voltage, "mV")
        row["voltage_V"] = round(voltage / 1000, 3)
        row["packet_id"] = data[12]
        return False
    if size == 15:
        mac = _mac_hex(data[:6], reverse=True)
        row["mac"] = mac
        _add_party(row, mac)
        _measure(row, "temperature_C", int.from_bytes(data[6:8], "little", signed=True) / 100, "°C")
        _measure(row, "humidity", int.from_bytes(data[8:10], "little") / 100, "%")
        voltage = int.from_bytes(data[10:12], "little")
        _measure(row, "battery_mv", voltage, "mV")
        row["voltage_V"] = round(voltage / 1000, 3)
        _measure(row, "battery_pct", data[12], "%")
        row["packet_id"] = data[13]
        row["trigger"] = data[14]
        return False
    return None


def _decode_switchbot(row: dict, data: bytes) -> bool | None:
    if not data:
        return None
    model = chr(data[0] & 0x7F)
    meter_models = {"T", "t", "i", "I", "4", "w", "W", "5", chr(0x14), chr(0x15)}
    if model not in meter_models or len(data) < 6:
        return None
    t0, t1, t2 = data[3], data[4], data[5]
    sign = 1 if t1 & 0x80 else -1
    temperature = sign * ((t1 & 0x7F) + (t0 & 0x0F) / 10.0)
    humidity = t2 & 0x7F
    _measure(row, "temperature_C", round(temperature, 1), "°C")
    _measure(row, "humidity", humidity, "%")
    _measure(row, "battery_pct", data[2] & 0x7F, "%")
    row["temperature_scale_fahrenheit"] = bool(t2 & 0x80)
    return False


def _expand_eddystone_url(scheme: int, encoded: bytes) -> str | None:
    prefix = _EDDYSTONE_SCHEMES.get(scheme)
    if prefix is None:
        return None
    out = [prefix]
    for byte in encoded:
        if byte in _EDDYSTONE_EXPANSIONS:
            out.append(_EDDYSTONE_EXPANSIONS[byte])
        elif 0x20 <= byte <= 0x7E:
            out.append(chr(byte))
        else:
            return None
    return "".join(out)


def _decode_eddystone(row: dict, data: bytes) -> bool | None:
    if not data:
        return None
    frame_type = data[0] & 0xF0
    if frame_type == 0x00:
        if len(data) < 18:
            return None
        row["eddystone_type"] = "uid"
        row.setdefault("tx_power_dbm", int.from_bytes(data[1:2], "big", signed=True))
        row["namespace"] = data[2:12].hex()
        row["namespace_id"] = row["namespace"]
        row["instance"] = data[12:18].hex()
        row["instance_id"] = row["instance"]
        return False
    if frame_type == 0x10:
        if len(data) < 3:
            return None
        row["eddystone_type"] = "url"
        row.setdefault("tx_power_dbm", int.from_bytes(data[1:2], "big", signed=True))
        url = _expand_eddystone_url(data[2], data[3:])
        if url is not None:
            row["url"] = url
        return False
    if frame_type == 0x20:
        if len(data) < 2:
            return None
        row["eddystone_type"] = "tlm"
        version = data[1]
        row["tlm_version"] = version
        if version == 0 and len(data) >= 14:
            millivolts = int.from_bytes(data[2:4], "big")
            if millivolts:
                _measure(row, "battery_mv", millivolts, "mV")
                row["voltage_V"] = round(millivolts / 1000, 3)
                _measure(row, "battery_pct", _battery_pct_from_voltage(millivolts), "%")
            temp_raw = int.from_bytes(data[4:6], "big", signed=True)
            if temp_raw != -32768:
                _measure(row, "temperature_C", temp_raw / 256.0, "°C")
            row["adv_count"] = int.from_bytes(data[6:10], "big")
            row["sec_count"] = int.from_bytes(data[10:14], "big")
            return False
        return True
    if frame_type == 0x30:
        if len(data) < 10:
            return None
        row["eddystone_type"] = "eid"
        row["eid"] = data[2:10].hex()
        return False
    return None


def _battery_pct_from_voltage(millivolts: int) -> float:
    voltage = millivolts / 1000
    if voltage >= 3.0:
        return 100.0
    if voltage >= 2.6:
        return round(60 + (voltage - 2.6) * 100, 1)
    if voltage >= 2.5:
        return round(40 + (voltage - 2.5) * 200, 1)
    if voltage >= 2.45:
        return round(20 + (voltage - 2.45) * 400, 1)
    return 0.0


def _decode_ruuvi(row: dict, body: bytes) -> bool | None:
    payload = body[2:]
    if not payload:
        return None
    fmt = payload[0]
    if fmt == 5 and len(payload) >= 24:
        row["ruuvi_format"] = 5
        temp_raw = int.from_bytes(payload[1:3], "big", signed=True)
        if temp_raw != -32768:
            _measure(row, "temperature_C", round(temp_raw / 200.0, 2), "°C")
        hum_raw = int.from_bytes(payload[3:5], "big")
        if hum_raw != 0xFFFF:
            _measure(row, "humidity", round(hum_raw / 400.0, 2), "%")
        pres_raw = int.from_bytes(payload[5:7], "big")
        if pres_raw != 0xFFFF:
            _measure(row, "pressure_hPa", round((pres_raw + 50000) / 100.0, 2), "hPa")
        raw_batt = int.from_bytes(payload[13:15], "big")
        battery = raw_batt >> 5
        if battery != 0x7FF:
            millivolts = battery + 1600
            _measure(row, "battery_mv", millivolts, "mV")
            row["voltage_V"] = round(millivolts / 1000, 3)
            _measure(row, "battery_pct", _battery_pct_from_voltage(millivolts), "%")
        tx_raw = raw_batt & 0x1F
        if tx_raw != 0x1F:
            row.setdefault("tx_power_dbm", -40 + tx_raw * 2)
        row["movement_counter"] = payload[15]
        sequence = int.from_bytes(payload[16:18], "big")
        row["measurement_sequence_number"] = sequence
        row["packet_id"] = sequence
        mac = _mac_hex(payload[18:24])
        row["mac"] = mac
        _add_party(row, mac)
        return False
    if fmt == 3 and len(payload) >= 14:
        row["ruuvi_format"] = 3
        humidity = payload[1]
        if humidity <= 200:
            _measure(row, "humidity", humidity / 2.0, "%")
        integer = payload[2]
        frac = payload[3]
        if frac < 100:
            sign = -1 if integer & 0x80 else 1
            temperature = ((integer & 0x7F) + frac / 100.0) * sign
            _measure(row, "temperature_C", round(temperature, 2), "°C")
        pressure = int.from_bytes(payload[4:6], "big")
        if pressure != 0xFFFF:
            _measure(row, "pressure_hPa", round((pressure + 50000) / 100.0, 2), "hPa")
        millivolts = int.from_bytes(payload[12:14], "big")
        _measure(row, "battery_mv", millivolts, "mV")
        row["voltage_V"] = round(millivolts / 1000, 3)
        _measure(row, "battery_pct", _battery_pct_from_voltage(millivolts), "%")
        return False
    return None


def _govee_temp_humidity(raw: bytes) -> tuple[float, float]:
    base = (raw[0] << 16) | (raw[1] << 8) | raw[2]
    negative = bool(base & 0x800000)
    value = base & 0x7FFFFF
    temperature = int(value / 1000) / 10.0
    if negative:
        temperature = -temperature
    humidity = (value % 1000) / 10.0
    return round(temperature, 1), round(humidity, 1)


def _decode_govee(row: dict, body: bytes, company: int, local_name: str) -> bool | None:
    payload = body[2:]
    size = len(payload)
    named = local_name.startswith(("Govee_", "GV")) or any(
        model in local_name
        for model in (
            "H5072",
            "H5075",
            "H5074",
            "H5051",
            "H5052",
            "H5071",
            "H5178",
            "B5178",
            "H5179",
        )
    )
    if not named and company not in (0xEC88, 0x8801, 0x8803, 0x8843, 0x0001):
        return None
    if size == 6:
        start = 2 if company == 0x0001 else 1
        temp, humi = _govee_temp_humidity(payload[start : start + 3])
        battery_byte = payload[start + 3]
        battery = battery_byte & 0x7F
        error = bool(battery_byte & 0x80)
        if -40 <= temp <= 100 and humi <= 100 and not error:
            _measure(row, "temperature_C", temp, "°C")
            _measure(row, "humidity", humi, "%")
        if battery <= 100:
            _measure(row, "battery_pct", battery, "%")
        return False
    if size == 7:
        _measure(
            row, "temperature_C", int.from_bytes(payload[1:3], "little", signed=True) / 100, "°C"
        )
        _measure(row, "humidity", int.from_bytes(payload[3:5], "little") / 100, "%")
        _measure(row, "battery_pct", payload[5], "%")
        return False
    if size == 9:
        if company == 0x0001 or "H5178" in local_name or "B5178" in local_name:
            temp, humi = _govee_temp_humidity(payload[3:6])
            battery = payload[6] & 0x7F
            error = bool(payload[6] & 0x80)
            row["sensor_id"] = payload[2]
            if -40 <= temp <= 100 and not error:
                _measure(row, "temperature_C", temp, "°C")
                _measure(row, "humidity", humi, "%")
            if battery <= 100:
                _measure(row, "battery_pct", battery, "%")
            return False
        start = 4 if company == 0x8801 or "H5179" in local_name else 1
        _measure(
            row,
            "temperature_C",
            int.from_bytes(payload[start : start + 2], "little", signed=True) / 100,
            "°C",
        )
        _measure(
            row, "humidity", int.from_bytes(payload[start + 2 : start + 4], "little") / 100, "%"
        )
        _measure(row, "battery_pct", payload[start + 4], "%")
        return False
    return None


def _decode_inkbird(row: dict, body: bytes, local_name: str, company: int) -> bool | None:
    name = local_name.lower()
    size = len(body)
    if not (name in _INKBIRD_NAMES or company == 0x2449):
        return None
    if size == 9:
        # IBS-TH sends temperature in place of the company identifier. A
        # company-prefixed payload has its probe byte outside 0/1/3.
        if body[0:2] == b"\xfc\x07" and body[4] not in (0, 1, 3):
            temp_raw = int.from_bytes(body[2:4], "little", signed=True)
            humidity_raw = int.from_bytes(body[4:6], "little")
            battery = body[7]
        else:
            temp_raw = int.from_bytes(body[0:2], "little", signed=True)
            humidity_raw = int.from_bytes(body[2:4], "little")
            battery = body[7]
        _measure(row, "temperature_C", temp_raw / 100, "°C")
        humidity = humidity_raw / 100
        if humidity <= 100:
            _measure(row, "humidity", humidity, "%")
        if battery <= 100:
            _measure(row, "battery_pct", battery, "%")
        return False
    if size == 18:
        _measure(row, "temperature_C", int.from_bytes(body[6:8], "little", signed=True) / 100, "°C")
        humidity = int.from_bytes(body[8:10], "little") / 100
        if humidity <= 100:
            _measure(row, "humidity", humidity, "%")
        if body[10] <= 100:
            _measure(row, "battery_pct", body[10], "%")
        return False
    return None


def _tp96_battery(voltage: int) -> float:
    raw = 52.317286 * math.tanh(voltage / 273.624277936 - 8.76485439394) + 51.06925
    return round(max(0.0, min(raw, 100.0)), 2)


def _fahrenheit_to_celsius(fahrenheit: float) -> float:
    return round((fahrenheit - 32) * 5 / 9, 1)


def _decode_thermopro(row: dict, body: bytes, local_name: str) -> bool | None:
    if not local_name.startswith(("TP34", "TP35", "TP39", "TP59", "TP96", "TP97")):
        return None
    size = len(body)
    if size == 23 and local_name.startswith("TP97"):
        (
            probe,
            ambient,
            battery_voltage,
            tip,
            center,
            end,
            _,
            _,
            _,
        ) = struct.unpack("<BHHfffHHH", body[:23])
        row["probe"] = probe + 1
        _measure(row, "temperature_C", _fahrenheit_to_celsius(tip - 54), "°C")
        _measure(row, "temperature_center_C", _fahrenheit_to_celsius(center - 54), "°C")
        _measure(row, "temperature_end_C", _fahrenheit_to_celsius(end - 54), "°C")
        _measure(row, "ambient_temperature_C", int(_fahrenheit_to_celsius(ambient - 54)), "°C")
        _measure(row, "battery_pct", _tp96_battery(battery_voltage), "%")
        return False
    if size in (7, 13) and local_name.startswith(("TP96", "TP97")):
        probe, internal, battery_voltage, ambient = struct.unpack("<BHHH", body[:7])
        row["probe"] = probe + 1
        _measure(row, "temperature_C", internal - 30, "°C")
        _measure(row, "ambient_temperature_C", ambient - 30, "°C")
        _measure(row, "battery_pct", _tp96_battery(battery_voltage), "%")
        return False
    if size >= 6 and local_name.startswith(("TP3", "TP59")):
        if body[0:2] in (b"\x88\xec", b"\xec\x88"):
            if size < 7:
                return None
            temp_raw = int.from_bytes(body[3:5], "little", signed=True)
            humidity = body[5]
            battery_value = body[6] & 3
        else:
            temp_raw = int.from_bytes(body[1:3], "little", signed=True)
            humidity = body[3]
            battery_value = body[4] & 3
        if battery_value in (0, 1, 2):
            _measure(row, "battery_pct", {0: 1, 1: 50, 2: 100}[battery_value], "%")
        row["battery_low"] = battery_value != 2
        if temp_raw in (-1, 0xFFFF) or humidity == 0xFF:
            return False
        _measure(row, "temperature_C", temp_raw / 10, "°C")
        _measure(row, "humidity", humidity, "%")
        return False
    return None


def _decode_ibeacon(row: dict, body: bytes) -> bool | None:
    if len(body) < 25 or body[2] != 0x02 or body[3] != 0x15:
        return None
    identifier = str(UUID(bytes=body[4:20]))
    row["ibeacon_uuid"] = identifier
    row["uuid"] = identifier
    row["major"] = int.from_bytes(body[20:22], "big")
    row["minor"] = int.from_bytes(body[22:24], "big")
    power = int.from_bytes(body[24:25], "big", signed=True)
    row.setdefault("tx_power_dbm", power)
    row["measured_power"] = power
    return False


def _advertisement(pdu, kind, raw, channel) -> dict | None:
    size = raw[1]
    payload = raw[2 : 2 + size]
    row: dict = {
        "certainty": "measured",
        "channel": channel,
        "pdu_type": pdu,
    }
    if kind == 7:
        adva, data = _extended_header(payload, row)
        if adva is None and "adv_mode" not in row:
            return None
    else:
        if len(payload) < 6:
            return None
        adva = payload[:6]
        data = payload[6:]
    if adva is not None:
        adva_text = _mac_hex(adva, reverse=True)
        row.update(
            adva=adva_text,
            tx_address_type="random" if raw[0] & 0x40 else "public",
            parties=[{"scheme": "ble-addr", "role": "sender", "value": adva_text}],
        )
    else:
        row["tx_address_type"] = "random" if raw[0] & 0x40 else "public"
    pos = 0
    uuids: list[str] = []
    short_name: str | None = None
    complete_name: str | None = None
    elements: list[tuple[int, bytes]] = []
    withhold = False
    clear = False
    while pos < len(data):
        length = data[pos]
        end = pos + 1 + length
        if not length:
            if any(data[pos:]):
                return None
            break
        if end > len(data):
            return None
        element_type, body = data[pos + 1], data[pos + 2 : end]
        pos = end
        elements.append((element_type, body))
        if element_type == 0x31:  # Encrypted Advertising Data (CSS Part A §1.23)
            withhold = True
        elif element_type in _UUID_WIDTHS:
            width = _UUID_WIDTHS[element_type]
            if len(body) % width:
                return None
            for at in range(0, len(body), width):
                chunk = body[at : at + width][::-1]
                uuids.append(str(UUID(bytes=chunk)) if width == 16 else chunk.hex())
        elif element_type == 0x01 and len(body) == 1:
            row["flags"] = body[0]
        elif element_type == 0x19 and len(body) == 2:
            row["appearance"] = int.from_bytes(body, "little")
        elif element_type == 0x08 and short_name is None:
            short_name = _local_name(body)
        elif element_type == 0x09 and complete_name is None:
            complete_name = _local_name(body)
        elif element_type == 0x0A and len(body) == 1:
            row["tx_power_dbm"] = int.from_bytes(body, signed=True)
        elif element_type == 0xFF and len(body) >= 2:
            row.setdefault("manufacturer_id", int.from_bytes(body[:2], "little"))
    local_name = complete_name or short_name
    for element_type, body in elements:
        if element_type in _SERVICE_DATA_WIDTHS:
            width = _SERVICE_DATA_WIDTHS[element_type]
            if len(body) < width:
                continue
            chunk = body[:width][::-1]
            uuid = str(UUID(bytes=chunk)) if width == 16 else chunk.hex()
            uuids.append(uuid)
            service = body[width:]
            if uuid == "fcd2":
                encrypted = _decode_bthome(row, service)
            elif uuid == "fe95":
                encrypted = _decode_mibeacon(row, service)
            elif uuid == "181a":
                encrypted = _decode_atc(row, service)
            elif uuid in ("fd3d", "0d00"):
                encrypted = _decode_switchbot(row, service)
            elif uuid == "feaa":
                encrypted = _decode_eddystone(row, service)
            else:
                encrypted = None
            if encrypted:
                withhold = True
            elif encrypted is False:
                clear = True
        elif element_type == 0xFF and len(body) >= 2:
            company = int.from_bytes(body[:2], "little")
            name = local_name or ""
            encrypted = None
            if company == 0x0499:
                encrypted = _decode_ruuvi(row, body)
            elif company == 0x004C:
                encrypted = _decode_ibeacon(row, body)
            else:
                encrypted = _decode_thermopro(row, body, name)
                if encrypted is None:
                    encrypted = _decode_inkbird(row, body, name, company)
                if encrypted is None:
                    encrypted = _decode_govee(row, body, company, name)
            if encrypted:
                withhold = True
            elif encrypted is False:
                clear = True
    if uuids:
        row["service_uuids"] = list(dict.fromkeys(uuids))
    if local_name is not None:
        row["local_name"] = local_name
    if withhold:
        if not clear:
            row["encrypted"] = True
    else:
        row["frame_hex"] = raw.hex()
    return row


def _edges(iq):
    block = 16  # 8 microseconds at the detector rate
    power = (np.abs(iq[: len(iq) // block * block]) ** 2).reshape(-1, block).mean(axis=1)
    if len(power) < 9:
        return
    # FFT channel banks leave a long, low tail in otherwise silent cuts.
    # Measure the immediate burst above both the floor and its own local tail.
    peak = ndimage.maximum_filter1d(power, size=99)
    hot = power > np.maximum(3 * max(float(np.median(power)), 1e-20), 0.05 * peak)
    for left, right in np.flatnonzero(np.diff(hot, prepend=False, append=False)).reshape(-1, 2):
        if 9 <= right - left <= _MAX_BLOCKS:
            a, b = int(left) * block, int(right) * block
            if _matches(iq[max(0, a - block) : a + 7 * block]):
                yield a, b


def read(iq, rate, mode, *, centre_hz, context=None):
    """Read checked, undirected advertisements on the specified primary RF channel."""
    channel = next((ch for ch, hz in _CHANNELS.items() if centre_hz == hz), None)
    if channel is None or mode not in MODES or rate < _RATE:
        raise ValueError("expected a centred BLE primary advertising channel at 2 MS/s or more")
    wave = np.asarray(iq, dtype=np.complex64)
    edges = list(_edges(_to_rate(wave, rate, _RATE)))
    if not edges:
        return
    wave = _to_rate(wave, rate, RATE)
    # 40 preamble/access-address bits and the 24-bit CRC. Charge a trial at
    # every half sample (8 MHz) over the whole recording; the union bound must
    # stay below 1e-6.
    certainty = label(
        context,
        seconds=len(wave) / RATE,
        bits=64.0,
        trials_per_second=8_000_000.0,
    )
    for left, right in edges:
        edge = left * (RATE // _RATE)
        stop = min(len(wave), right * (RATE // _RATE) + 64)
        # The survey detects power in 8 us blocks. Recover the four sample
        # phases and electrical centre around that edge, using the full prefix.
        start = max(0, edge - 32)
        prefix_at = np.arange(start, min(edge + 65, stop - 4 * len(_PREFIX)))
        at = prefix_at[:, None] + np.arange(len(_PREFIX)) * 4
        phase = np.angle(wave[at + 3] * wave[at].conj())
        high, low = phase[:, _PREFIX > 0].mean(axis=1), phase[:, _PREFIX < 0].mean(axis=1)
        bias, swing = (high + low) / 2, (high - low) / 2
        good = np.flatnonzero(
            ((phase - bias[:, None]) * _PREFIX > 0).all(axis=1)
            & (swing > 0.5)
            & (np.abs(bias) <= _MAX_BIAS_RAD)
        )
        for i in good[np.argsort(-swing[good])]:
            first = int(prefix_at[i])
            at = np.arange(first + 4 * len(_PREFIX), stop - 3, 4)[:_MAX_BITS]
            if len(at) < 8 * 11:
                continue
            bits = np.angle(wave[at + 3] * wave[at].conj()) > bias[i]
            packet = _packet(bits, channel)
            if packet is None:
                continue
            # Silence must not stand in for the end of a checked packet.
            if np.min(abs(wave[at[: len(packet[2]) * 8] + 1])) < 0.15 * abs(wave[first + 15]):
                continue
            row = _advertisement(*packet, channel)
            if row is not None:
                if not row.get("encrypted"):
                    row["certainty"] = certainty
                yield first / RATE, "BLE CRC-24", row
                break
