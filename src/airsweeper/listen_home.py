"""G.9959 MAC headers, RAMSES II telemetry and Delta Dore X3D dispatch.

Z-Wave layouts follow ITU-T G.9959 / Silicon Labs Z-Wave specs and the
openly licensed zwave-js MPDU and OpenZWave Command Class decoders. RAMSES II
and OpenTherm 2.2 layouts follow the openly licensed ramses_rf/ramses_tx
project and the OpenTherm 2.2 specification. X3D is decoded natively in
listen_tones.
"""

from collections import Counter
from datetime import date, datetime

from airsweeper import listen_tones
from airsweeper.detectors.srd import RAMSES_MESSAGES
from airsweeper.listen_fields import fields
from airsweeper.listen_srd import frames

NAME = "listen_home"
VERSION = 5
COUNTED_MODES = frozenset({"ramses2"})
MODES = ("zwave", "ramses2", "x3d")


def temperatures(data):
    # RAMSES RF parsers 1290, 2309 and 30C9. Each entry starts with a zone.
    key = {"1290": "outdoor", "2309": "setpoint", "30c9": "temperature"}.get(data["opcode"])
    body = bytes.fromhex(data["body_hex"])
    if not key or len(body) % 3 or (key == "outdoor" and len(body) != 3):
        return []
    values = []
    for n in range(0, len(body), 3):
        raw = int.from_bytes(body[n + 1 : n + 3], "big", signed=True)
        if -27315 < raw < 32767:
            values.append({"name": f"{key}_{body[n]}_{n // 3}", "value": raw / 100, "unit": "°C"})
    return values


# Clear layouts from RAMSES RF's parser and OpenTherm data IDs. Unknown
# versions and vendor-specific tails do not establish a reading.
_OPENTHERM = {
    1: ("ch_setpoint_C", "°C"),
    9: ("room_override_setpoint_C", "°C"),
    14: ("max_modulation_pct", "%"),
    16: ("room_setpoint_C", "°C"),
    17: ("modulation_pct", "%"),
    18: ("ch_pressure_bar", "bar"),
    19: ("dhw_flow_l_min", "l/min"),
    25: ("boiler_temperature_C", "°C"),
    26: ("dhw_temperature_C", "°C"),
    27: ("outdoor_temperature_C", "°C"),
    28: ("return_temperature_C", "°C"),
    33: ("exhaust_temperature_C", "°C"),
    56: ("dhw_setpoint_C", "°C"),
    57: ("ch_max_setpoint_C", "°C"),
}
_OPENTHERM_COUNTERS = {
    113: ("burner_failed_starts", "count"),
    114: ("flame_low_signals", "count"),
    116: ("burner_starts", "count"),
    117: ("ch_pump_starts", "count"),
    118: ("dhw_pump_starts", "count"),
    119: ("dhw_burner_starts", "count"),
    120: ("burner_hours", "h"),
    121: ("ch_pump_hours", "h"),
    122: ("dhw_pump_hours", "h"),
    123: ("dhw_burner_hours", "h"),
}
_OPENTHERM_UNAVAILABLE = b"\x19\x80"
_OPENTHERM_INVALID = {
    18: frozenset({b"\x47\xab"}),
    19: frozenset({b"\x47\xab"}),
    24: frozenset({b"\x47\xab"}),
    25: frozenset({b"\x47\xab"}),
    26: frozenset({b"\x47\xab"}),
    27: frozenset({b"\x47\xab"}),
    28: frozenset({b"\x47\xab"}),
}
_ZON_MODE_MAP = {
    0x00: "follow_schedule",
    0x01: "advanced_override",
    0x02: "permanent_override",
    0x03: "countdown_override",
    0x04: "temporary_override",
}
_31DA_FAN_INFO = {
    0x00: "off",
    0x01: "speed 1, low",
    0x02: "speed 2, medium",
    0x03: "speed 3, high",
    0x04: "speed 4",
    0x05: "speed 5",
    0x06: "speed 6",
    0x07: "speed 7",
    0x08: "speed 8",
    0x09: "speed 9",
    0x0A: "speed 10",
    0x0B: "speed 1 temporary override",
    0x0C: "speed 2 temporary override",
    0x0D: "speed 3 temporary override",
    0x0E: "speed 4 temporary override",
    0x0F: "speed 5 temporary override",
    0x10: "speed 6 temporary override",
    0x11: "speed 7 temporary override",
    0x12: "speed 8 temporary override",
    0x13: "speed 9 temporary override",
    0x14: "speed 10 temporary override",
    0x15: "away",
    0x16: "absolute minimum",
    0x17: "boost",
    0x18: "auto",
    0x19: "auto_night",
    0x1A: "-unknown 0x1A-",
    0x1B: "-unknown 0x1B-",
    0x1C: "-unknown 0x1C-",
    0x1D: "-unknown 0x1D-",
    0x1E: "-unknown 0x1E-",
    0x1F: "-unknown 0x1F-",
}
_CO2_FAULT_MAP = {
    0x80: "short_circuit",
    0x81: "open_circuit",
    0x82: "unavailable",
    0x83: "out_of_range_high",
    0x84: "out_of_range_low",
    0x85: "unreliable",
}


def _ramses_dtm(raw6):
    if len(raw6) < 6 or raw6[:6] == b"\xff" * 6:
        return None
    value = "00" + raw6[:6].hex().upper()
    try:
        return datetime(
            year=int(value[10:14], 16),
            month=int(value[8:10], 16),
            day=int(value[6:8], 16),
            hour=int(value[4:6], 16) & 0x1F,
            minute=int(value[2:4], 16),
            second=int(value[:2], 16) & 0x7F,
        ).isoformat(timespec="seconds")
    except ValueError:
        return None


def _ramses_s16(raw):
    return int.from_bytes(raw, "big", signed=True)


def _signed(raw):
    return int.from_bytes(raw, "big", signed=True)


def _temperature(raw):
    value = _signed(raw)
    if value >= -27315 and raw not in (b"\x31\xff", b"\x7e\xff", b"\x7f\xff"):
        return value / 100
    return None


def _device_info(body):
    result = {
        "info_type": body[0],
        "manufacturer_sub_id": body[3],
        "product_id": body[4],
        "oem_code": body[7],
    }
    # There are two dates, but their meanings vary by device.
    for i, at in enumerate((10, 14), 1):
        day, month = body[at : at + 2]
        year = int.from_bytes(body[at + 2 : at + 4], "big")
        try:
            result[f"device_date_{i}"] = date(year, month, day & 31).isoformat()
        except ValueError:
            continue
    model = body[18:].partition(b"\0")[0].strip()
    if model and all(32 <= c <= 126 for c in model):
        result["device_model"] = model.decode("ascii")
    return result


def _decode_co2(raw):
    if raw in (0x7FFF, 0xFFFF):
        return None, None
    hi = raw >> 8
    if hi in _CO2_FAULT_MAP:
        return None, _CO2_FAULT_MAP[hi]
    return raw, None


def _parse_31da(body):
    facts = {}
    readings = []

    def measure(name, unit, value):
        if value is not None:
            readings.append({"name": name, "unit": unit, "value": value})

    if len(body) < 29:
        return facts, readings
    fault_map = {
        0xF0: "short_circuit",
        0xF1: "open_circuit",
        0xF2: "unavailable",
        0xF3: "out_of_range_high",
        0xF4: "out_of_range_low",
        0xF5: "unreliable",
        0x80: "short_circuit",
        0x81: "open_circuit",
        0x82: "unavailable",
        0x83: "out_of_range_high",
        0x84: "out_of_range_low",
        0x85: "unreliable",
    }

    def unsigned_fault(hex_str):
        high = int(hex_str[:2], 16)
        if high >> 4 not in (0x8, 0xD, 0xF):
            return None
        return {
            **fault_map,
            0xFD: "stuck_valve",
            0xFE: "stuck_actuator",
        }.get(high, f"invalid_{hex_str}")

    def percent_fault(raw):
        if 0xF0 <= raw <= 0xF5:
            return fault_map[raw]
        return None

    facts["hvac_id"] = body[0]
    fan_info = body[18]
    if fan_info in (0xEF, 0xFF):
        facts["fan_info"] = None
    else:
        facts["fan_info"] = _31DA_FAN_INFO.get(fan_info & 0x1F, f"-unknown 0x{fan_info:02X}-")
    raw = body[19]
    if raw in (0xEF, 0xFF):
        facts["exhaust_fan_speed"] = None
    elif fault := percent_fault(raw):
        facts["exhaust_fan_speed"] = None
        facts["exhaust_fan_speed_fault"] = fault
    elif raw <= 200:
        facts["exhaust_fan_speed"] = raw / 200
        measure("exhaust_fan_pct", "%", raw / 2)
    else:
        facts["exhaust_fan_speed"] = None
    aq_raw = body[1:3]
    if aq_raw == b"\xef\x00":
        facts["air_quality"] = None
    else:
        high = aq_raw[0]
        if high == 0xEF:
            facts["air_quality"] = None
        elif high in (0xF0, 0xF1, 0xF2, 0xF3, 0xF4, 0xF5, 0xFD, 0xFE, 0xFF):
            facts["air_quality_fault"] = {
                0xF0: "short_circuit",
                0xF1: "open_circuit",
                0xF2: "unavailable",
                0xF3: "out_of_range_high",
                0xF4: "out_of_range_low",
                0xF5: "unreliable",
                0xFD: "stuck_valve",
                0xFE: "stuck_actuator",
                0xFF: "other_fault",
            }.get(high, f"invalid_{aq_raw.hex().upper()}")
        elif high <= 200:
            facts["air_quality"] = high / 200
            basis = {0x10: "voc", 0x20: "co2", 0x40: "rel_humidity"}.get(
                body[2], f"unknown_{body[2]:02X}"
            )
            facts["air_quality_basis"] = basis
            measure("air_quality_pct", "%", high / 2)
        else:
            facts["air_quality"] = None
    co2 = int.from_bytes(body[3:5], "big")
    if co2 != 0x7FFF:
        level, fault = _decode_co2(co2)
        facts["co2_level"] = level
        if fault is not None:
            facts["co2_level_fault"] = fault
        if level is not None:
            measure("co2_ppm", "ppm", level)
    for idx, key, name in (
        (5, "indoor_humidity", "indoor_humidity_pct"),
        (6, "outdoor_humidity", "outdoor_humidity_pct"),
    ):
        raw = body[idx]
        if raw in (0xEF, 0xFF):
            facts[key] = None
        elif raw in fault_map:
            facts[key] = None
            facts[f"{key}_fault"] = fault_map[raw]
        elif raw <= 100:
            facts[key] = raw / 100
            measure(name, "%", raw)
        else:
            facts[key] = None
    for start, key, name in (
        (7, "exhaust_temp", "exhaust_temperature_C"),
        (9, "supply_temp", "supply_temperature_C"),
        (11, "indoor_temp", "indoor_temperature_C"),
        (13, "outdoor_temp", "outdoor_temperature_C"),
    ):
        raw = body[start : start + 2]
        if raw in (b"\x7f\xff", b"\x31\xff"):
            facts[key] = None
        elif raw[0] in (0x80, 0x81, 0x82, 0x83, 0x84, 0x85):
            facts[key] = None
            facts[f"{key}_fault"] = fault_map.get(raw[0], f"invalid_{raw.hex().upper()}")
        else:
            value = _ramses_s16(raw) / 100
            if -273.15 < value < 200:
                facts[key] = value
                measure(name, "°C", value)
            else:
                facts[key] = None
    caps = int.from_bytes(body[15:17], "big")
    if caps == 0x7FFF:
        facts["speed_capabilities"] = None
    else:
        abilities = {
            15: "off",
            14: "low_med_high",
            13: "timer",
            12: "boost",
            11: "auto",
            10: "speed_4",
            9: "speed_5",
            8: "speed_6",
            7: "speed_7",
            6: "speed_8",
            5: "speed_9",
            4: "speed_10",
            3: "auto_night",
            2: "reserved",
            1: "post_heater",
            0: "pre_heater",
        }
        facts["speed_capabilities"] = [name for bit, name in abilities.items() if caps & (1 << bit)]
    if body[17] == 0xEF:
        facts["bypass_position"] = None
    elif body[17] in (0xF0, 0xF1, 0xFF):
        facts["bypass_position"] = None
        facts["bypass_position_fault"] = {
            0xF0: "open_circuit",
            0xF1: "short_circuit",
            0xFF: "other_fault",
        }[body[17]]
    elif body[17] <= 200:
        facts["bypass_position"] = body[17] / 200
        measure("bypass_position_pct", "%", body[17] / 2)
    else:
        facts["bypass_position"] = None
    raw = body[20]
    if raw in (0xEF, 0xFF):
        facts["supply_fan_speed"] = None
    elif fault := percent_fault(raw):
        facts["supply_fan_speed"] = None
        facts["supply_fan_speed_fault"] = fault
    elif raw <= 200:
        facts["supply_fan_speed"] = raw / 200
        measure("supply_fan_pct", "%", raw / 2)
    else:
        facts["supply_fan_speed"] = None
    remaining = body[21:23]
    if remaining == b"\x00\x00":
        facts["remaining_mins"] = 0
        measure("remaining_mins", "min", 0)
    elif remaining in (b"\x3f\xff", b"\xff\xff"):
        facts["remaining_mins"] = None
    else:
        value = int.from_bytes(remaining, "big")
        facts["remaining_mins"] = value
        measure("remaining_mins", "min", value)
    for idx, key, name in (
        (23, "post_heat", "post_heat_pct"),
        (24, "pre_heat", "pre_heat_pct"),
    ):
        raw = body[idx]
        if raw in (0xEF, 0xFF):
            facts[key] = None
        elif fault := percent_fault(raw):
            facts[key] = None
            facts[f"{key}_fault"] = fault
        elif raw <= 200:
            facts[key] = raw / 200
            measure(name, "%", raw / 2)
        else:
            facts[key] = None
    for start, key, name in (
        (25, "supply_flow", "supply_flow_m3_h"),
        (27, "exhaust_flow", "exhaust_flow_m3_h"),
    ):
        raw = body[start : start + 2]
        if raw == b"\x7f\xff":
            facts[key] = None
        elif fault := unsigned_fault(raw.hex().upper()):
            facts[key] = None
            facts[f"{key}_fault"] = fault
        else:
            value = int.from_bytes(raw, "big") / 100
            facts[key] = value
            measure(name, "m³/h", value)
    return facts, readings


def _telemetry(opcode, body):
    facts = {}
    measurements = []

    def measure(name, unit, value):
        if value is not None:
            measurements.append({"name": name, "unit": unit, "value": value})

    def percent(name, raw, scale=200):
        if raw <= scale:
            measure(name, "%", raw * 100 / scale)

    n = len(body)
    if opcode == "10e0" and n in (19, 28, 29, 30, 36, 38):
        facts.update(_device_info(body))
    elif opcode == "313f" and n == 9:
        try:
            local = datetime(
                int.from_bytes(body[7:9], "big"),
                body[6],
                body[5],
                body[4] & 31,
                body[3],
                body[2] & 127,
            )
        except ValueError:
            pass
        else:
            facts.update(
                clock_index=body[0],
                device_time=local.isoformat(),
                daylight_saving=bool(body[2] & 128),
            )
    elif opcode == "0008" and n == 2:
        facts["domain_index"] = body[0]
        percent("relay_demand_pct", body[1])
    elif opcode == "3ef0" and n in (3, 6, 9):
        facts.update(domain_index=body[0], actuator_flags=body[2])
        # Short relay frames use half-percent steps. OpenTherm bridges use whole percent.
        percent("modulation_pct", body[1], 200 if n == 3 else 100)
    elif opcode == "3ef1" and n in (6, 7):
        at = n - 6
        if at:
            facts["domain_index"] = body[0]
        facts["actuator_flags"] = body[4 if n == 6 else 6]
        cycle, actuator = _signed(body[at : at + 2]), _signed(body[at + 2 : at + 4])
        if -7200 < cycle < 7200:
            facts["cycle_countdown_s"] = cycle
        if 0 <= actuator < 7200:
            facts["actuator_countdown_s"] = actuator
        percent("modulation_pct", body[5])
    elif opcode == "1100" and n in (4, 5, 8):
        facts["domain_index"] = body[0]
        for name, raw, low, high in zip(
            ("cycle_rate_per_hour", "minimum_on_min", "minimum_off_min"),
            body[1:4],
            (4, 4, 0),
            (48, 120, 60),
            strict=True,
        ):
            if low <= raw <= high:
                facts[name] = raw / 4
        if n == 8 and (band := _temperature(body[5:7])) is not None and 1.5 <= band <= 3:
            facts["proportional_band_C"] = band
    elif opcode == "1260" and n == 3:
        facts["dhw_index"] = body[0]
        measure("dhw_temperature_C", "°C", _temperature(body[1:]))
    elif opcode == "12a0" and n in (2, 6):
        facts["sensor_index"] = body[0]
        percent("humidity_pct", body[1], 100)
        if n == 6:
            measure("indoor_temperature_C", "°C", _temperature(body[2:4]))
            measure("dew_point_C", "°C", _temperature(body[4:6]))
    elif opcode == "3150" and n and not n % 2:
        facts["zone_indices"] = list(body[::2])
        for i, (zone, raw) in enumerate(zip(body[::2], body[1::2], strict=True)):
            name = "heat_demand_pct" if n == 2 else f"heat_demand_pct_{zone}_{i}"
            percent(name, 200 if raw == 202 else raw)
    elif opcode == "1060" and n == 3 and body[2] in (0, 1):
        facts.update(sensor_index=body[0], battery_low=not body[2])
        if body[1]:  # Zero is the unavailable-level marker, not a reading.
            percent("battery_pct", body[1])
    elif opcode == "0004" and n == 22:
        facts["zone_index"] = body[0]
        facts["zone_idx"] = body[0]
        name_raw = body[2:22]
        if name_raw == b"\x7f" * 20:
            facts["name"] = None
            facts["zone_name"] = None
        else:
            name = name_raw.rstrip(b"\x00").decode("ascii", errors="replace")
            facts["name"] = name
            facts["zone_name"] = name
    elif opcode == "0004" and n == 3:
        facts["zone_index"] = body[0]
        facts["zone_idx"] = body[0]
        setpoint = _temperature(body[1:3])
        facts["setpoint"] = setpoint
        facts["setpoint_C"] = setpoint
        facts["setpoint_temp"] = setpoint
        measure("setpoint_C", "°C", setpoint)
    elif opcode == "2349" and n in (4, 7, 13):
        facts["zone_index"] = body[0]
        setpoint = _temperature(body[1:3])
        mode = body[3]
        facts.update(
            zone_idx=body[0],
            setpoint=setpoint,
            setpoint_C=setpoint,
            setpoint_temp=setpoint,
            mode_code=mode,
            mode=_ZON_MODE_MAP.get(mode, f"unknown_{mode:02X}"),
        )
        if setpoint is not None:
            measure("setpoint_C", "°C", setpoint)
        if n >= 7 and body[4:7] != b"\xff\xff\xff":
            duration = int.from_bytes(body[4:7], "big")
            facts["duration"] = duration
            facts["duration_minutes"] = duration
        if n >= 13:
            until = _ramses_dtm(body[7:13])
            if until is not None:
                facts["until"] = until
                facts["until_dtm"] = until
    elif opcode == "2389" and n == 3:
        facts["zone_index"] = body[0]
        facts["zone_idx"] = body[0]
        setpoint = _temperature(body[1:3])
        facts["setpoint"] = setpoint
        facts["setpoint_C"] = setpoint
        facts["setpoint_temp"] = setpoint
        measure("setpoint_C", "°C", setpoint)
    elif opcode == "12b0" and n in (2, 3):
        facts["zone_index"] = body[0]
        facts["zone_idx"] = body[0]
        if n == 3 and body[1:3] == b"\xff\xff":
            facts["window_open"] = None
            facts["window_state"] = None
        else:
            opened = bool(body[1])
            facts["window_open"] = opened
            facts["window_state"] = "open" if opened else "closed"
    elif opcode == "1298" and n in (2, 3):
        if n == 3:
            facts["domain_index"] = body[0]
            raw = int.from_bytes(body[1:3], "big")
        else:
            raw = int.from_bytes(body[0:2], "big")
        level, fault = _decode_co2(raw)
        facts["co2_level"] = level
        facts["co2_ppm"] = level
        if fault is not None:
            facts["co2_level_fault"] = fault
        if level is not None:
            measure("co2_ppm", "ppm", level)
    elif opcode == "31da" and n >= 29:
        vent_facts, vent_readings = _parse_31da(body)
        facts.update(vent_facts)
        measurements.extend(vent_readings)
    elif opcode == "3220" and n == 5 and not body[1] & 15:
        word = int.from_bytes(body[1:], "big")
        if not word.bit_count() % 2:
            kind, data_id = body[1] >> 4 & 7, body[2]
            facts["opentherm"] = {"index": body[0], "message_type": kind, "data_id": data_id}
            if kind in (4, 5):
                raw2 = body[3:]
                if data_id == 0:
                    hb, lb = raw2
                    facts["opentherm_status"] = {
                        "master": hb,
                        "slave": lb,
                        "ch_enable": bool(hb & 1),
                        "dhw_enable": bool(hb & 2),
                        "cooling_enable": bool(hb & 4),
                        "otc_active": bool(hb & 8),
                        "ch2_enable": bool(hb & 16),
                        "summer_mode": bool(hb & 32),
                        "dhw_blocking": bool(hb & 64),
                        "fault": bool(lb & 1),
                        "ch_active": bool(lb & 2),
                        "dhw_active": bool(lb & 4),
                        "flame_on": bool(lb & 8),
                        "cooling_active": bool(lb & 16),
                        "ch2_active": bool(lb & 32),
                        "diagnostic": bool(lb & 64),
                    }
                elif raw2 == _OPENTHERM_UNAVAILABLE:
                    # ramses_rf treats 0x1980 as unavailable for nonzero OpenTherm IDs.
                    pass
                elif data_id in _OPENTHERM:
                    invalid = _OPENTHERM_INVALID.get(data_id, frozenset())
                    if raw2 not in invalid and raw2 not in (b"\x7f\xff", b"\xff\xff"):
                        name, unit = _OPENTHERM[data_id]
                        value = _signed(raw2) if data_id == 33 else _signed(raw2) / 256
                        measure(name, unit, value)
                elif data_id == 15:
                    facts["max_boiler_capacity_kw"] = raw2[0]
                    facts["min_modulation_pct"] = raw2[1]
                    measure("max_boiler_capacity_kw", "kW", raw2[0])
                    if raw2[1] <= 100:
                        measure("min_modulation_pct", "%", raw2[1])
                elif data_id in _OPENTHERM_COUNTERS:
                    name, unit = _OPENTHERM_COUNTERS[data_id]
                    measure(name, unit, int.from_bytes(raw2, "big"))
                elif data_id == 2:
                    facts["opentherm_master_config"] = int.from_bytes(raw2, "big")
                elif data_id == 3:
                    facts["opentherm_slave_config"] = int.from_bytes(raw2, "big")
                elif data_id == 5:
                    hb, lb = raw2
                    facts["opentherm_faults"] = {"fault_flags": hb, "oem_fault_code": lb}
                    facts["fault_flags"] = hb
                    facts["oem_fault_code"] = lb
                elif data_id == 6:
                    facts["opentherm_remote_flags"] = int.from_bytes(raw2, "big")
                elif data_id == 73:
                    facts["opentherm_oem_code"] = int.from_bytes(raw2, "big")
                elif data_id in (48, 49):
                    hb, lb = raw2
                    if 0 < hb <= 100 and lb <= hb:
                        prefix = "dhw_setpoint" if data_id == 48 else "ch_setpoint"
                        facts[f"{prefix}_bounds"] = [lb, hb]
                        measure(f"{prefix}_min_C", "°C", lb)
                        measure(f"{prefix}_max_C", "°C", hb)
    return facts, measurements


def parse_frame(raw: bytes) -> dict | None:
    """Read a complete, clear RAMSES II wire frame, including its sum byte."""
    if not 8 <= len(raw) <= 271 or raw[0] & 128 or sum(raw) % 256:
        return None
    head = raw[0]
    length_at = 3 + 3 * (3, 1, 2, 2)[head >> 2 & 3] + (head & 3).bit_count()
    if length_at >= len(raw) - 1 or raw[length_at] != len(raw) - length_at - 2:
        return None
    data = fields("ramses2", {"frame_hex": raw.hex(), "variant": "sum-zero"})
    data.update(
        type=RAMSES_MESSAGES[head >> 4 & 3],
        header=head,
        address_mode=head >> 2 & 3,
        parameter_flags=head & 3,
    )
    _describe(data)
    return data


def _describe(data):
    data["parties"] = [
        {"scheme": "ramses2", "value": address, "role": f"address-{i}"}
        for i, address in enumerate(data["addresses"])
    ]
    if data["variant"] == "sum-zero" and data["type"] != "request":
        data["measurements"] = temperatures(data)
        if not data["header"] & 128 and data["type"] in ("information", "response"):
            facts, readings = _telemetry(data["opcode"], bytes.fromhex(data["body_hex"]))
            if facts:
                data["telemetry"] = facts
            data["measurements"].extend(readings)


_ZWAVE_SENSOR_TYPES = {
    1: ("temperature", "°C"),
    2: ("general_purpose", "1"),
    3: ("luminance", "1"),
    4: ("power", "W"),
    5: ("humidity", "%"),
    6: ("velocity", "m/s"),
    7: ("direction", "°"),
    8: ("atmospheric_pressure", "kPa"),
    9: ("barometric_pressure", "kPa"),
    10: ("solar_radiation", "W/m²"),
    11: ("dew_point", "°C"),
    12: ("rain_rate", "mm/h"),
    13: ("tide_level", "m"),
    14: ("weight", "kg"),
    15: ("voltage", "V"),
    16: ("current", "A"),
    17: ("co2", "ppm"),
    18: ("air_flow", "m³/h"),
    19: ("tank_capacity", "l"),
    20: ("distance", "m"),
    21: ("angle_position", "°"),
    22: ("rotation", "rpm"),
    23: ("water_temperature", "°C"),
    24: ("soil_temperature", "°C"),
    25: ("seismic_intensity", "1"),
    26: ("seismic_magnitude", "1"),
    27: ("ultraviolet", "1"),
    28: ("electrical_resistivity", "Ωm"),
    29: ("electrical_conductivity", "S/m"),
    30: ("loudness", "dB"),
    31: ("moisture", "%"),
    32: ("frequency", "Hz"),
    33: ("time", "s"),
    34: ("target_temperature", "°C"),
    35: ("pm25", "µg/m³"),
    36: ("formaldehyde", "ppm"),
    37: ("radon", "Bq/m³"),
    38: ("methane", "ppm"),
    39: ("voc", "ppm"),
    40: ("carbon_monoxide", "ppm"),
    41: ("soil_humidity", "%"),
    42: ("soil_reactivity", "pH"),
    43: ("soil_salinity", "1"),
    44: ("heart_rate", "bpm"),
    45: ("blood_pressure", "mmHg"),
}
_ZWAVE_SENSOR_SCALES = {
    1: {0: ("temperature_C", "°C"), 1: ("temperature_F", "°F")},
    3: {0: ("luminance_pct", "%"), 1: ("illuminance_lux", "lx")},
    4: {0: ("power_W", "W"), 1: ("power_btu_h", "Btu/h")},
    5: {0: ("humidity_pct", "%"), 1: ("humidity_g_m3", "g/m³")},
    6: {0: ("velocity", "m/s"), 1: ("velocity_mph", "Mph")},
    7: {0: ("direction_deg", "°")},
    8: {0: ("pressure_kPa", "kPa"), 1: ("pressure_inHg", "inHg")},
    9: {0: ("pressure_kPa", "kPa"), 1: ("pressure_inHg", "inHg")},
    11: {0: ("dew_point", "°C"), 1: ("dew_point_F", "°F")},
    12: {0: ("rain_rate", "mm/h"), 1: ("rain_rate_in_h", "in/h")},
    13: {0: ("tide_level", "m"), 1: ("tide_level_ft", "ft")},
    14: {0: ("weight", "kg"), 1: ("weight_lb", "lb")},
    15: {0: ("voltage_V", "V"), 1: ("voltage_mV", "mV")},
    16: {0: ("current_A", "A"), 1: ("current_mA", "mA")},
    17: {0: ("co2_ppm", "ppm")},
    18: {0: ("air_flow", "m³/h"), 1: ("air_flow_cfm", "cfm")},
    19: {
        0: ("tank_capacity", "l"),
        1: ("tank_capacity_m3", "m³"),
        2: ("tank_capacity_gal", "gallon"),
    },
    20: {0: ("distance_m", "m"), 1: ("distance_cm", "cm"), 2: ("distance_ft", "ft")},
    21: {
        0: ("angle_position", "°"),
        1: ("angle_position_deg_n", "°N"),
        2: ("angle_position_deg_s", "°S"),
    },
    22: {0: ("rotation", "rpm"), 1: ("rotation_Hz", "Hz")},
    23: {0: ("water_temperature", "°C"), 1: ("water_temperature_F", "°F")},
    24: {0: ("soil_temperature", "°C"), 1: ("soil_temperature_F", "°F")},
    30: {0: ("loudness", "dB"), 1: ("loudness_dBA", "dBA")},
    31: {
        0: ("moisture", "%"),
        1: ("moisture_m3_m3", "m³/m³"),
        2: ("moisture_kOhm", "kΩ"),
        3: ("moisture_aw", "aw"),
    },
    32: {0: ("frequency", "Hz"), 1: ("frequency_kHz", "kHz")},
    34: {0: ("target_temperature", "°C"), 1: ("target_temperature_F", "°F")},
    37: {0: ("radon", "Bq/m³"), 1: ("radon_pCi_l", "pCi/l")},
    45: {0: ("blood_pressure", "mmHg"), 1: ("blood_pressure_diastolic", "mmHg")},
}
_ZWAVE_METER_TYPES = {
    0: "electric",
    1: "electric",
    2: "gas",
    3: "water",
    4: "heating",
    5: "cooling",
}
_ZWAVE_METER_SCALES = {
    1: {
        0: ("energy_kWh", "kWh"),
        1: ("apparent_energy_kVAh", "kVAh"),
        2: ("power_W", "W"),
        3: ("pulses", "pulses"),
        4: ("voltage_V", "V"),
        5: ("current_A", "A"),
        6: ("power_factor", "1"),
        7: ("reactive_power_kvar", "kvar"),
        8: ("reactive_energy_kvarh", "kvarh"),
    },
    2: {
        0: ("volume_m3", "m³"),
        1: ("volume_ft3", "ft³"),
        3: ("pulses", "pulses"),
    },
    3: {
        0: ("volume_m3", "m³"),
        1: ("volume_ft3", "ft³"),
        2: ("volume_gal", "gal"),
        3: ("pulses", "pulses"),
    },
    4: {0: ("energy_kWh", "kWh")},
    5: {0: ("energy_kWh", "kWh")},
}
_ZWAVE_SETPOINTS = {
    0: "unused",
    1: "heating",
    2: "cooling",
    7: "furnace",
    8: "dry_air",
    9: "moist_air",
    10: "auto_changeover",
    11: "heating_economy",
    12: "cooling_economy",
    13: "away_heating",
    14: "away_cooling",
    15: "full_power",
}


def _zwave_float(data):
    """OpenZWave CommandClass::ExtractValue over a size/precision/scale header."""
    if not data:
        return None
    head = data[0]
    size = head & 0x07
    if not size or len(data) < 1 + size:
        return None
    precision = (head & 0xE0) >> 5
    scale = (head & 0x18) >> 3
    raw = int.from_bytes(data[1 : 1 + size], "big", signed=True)
    return raw / (10**precision), precision, scale


def _zwave_command_class(cc, command, params):
    """Decode the clear Command Classes named by issue #1639."""
    facts = {}
    measurements = []

    def measure(name, unit, value):
        if value is not None:
            measurements.append({"name": name, "unit": unit, "value": value})

    if cc == 0x31 and command == 0x05 and len(params) >= 3:
        sensor_type = params[0]
        parsed = _zwave_float(params[1:])
        if parsed is not None:
            value, precision, scale = parsed
            base_name, base_unit = _ZWAVE_SENSOR_TYPES.get(sensor_type, ("sensor", "1"))
            if scales := _ZWAVE_SENSOR_SCALES.get(sensor_type):
                name, unit = scales.get(scale, (base_name, "1"))
            else:
                name, unit = base_name, base_unit
            facts.update(
                sensor_type=sensor_type,
                sensor_type_name=base_name,
                precision=precision,
                scale=scale,
                value=value,
                **{name: value},
            )
            measure(name, unit, value)
    elif cc == 0x31 and command == 0x02 and params:
        types = []
        for i, byte in enumerate(params):
            for bit in range(8):
                if byte & (1 << bit):
                    types.append(i * 8 + bit + 1)
        facts["sensor_types"] = types
    elif cc == 0x32 and command == 0x02 and len(params) >= 3:
        info = params[0]
        meter_type = info & 0x1F
        parsed = _zwave_float(params[1:])
        if parsed is not None:
            value, precision, scale1 = parsed
            scale = scale1 | ((info & 0x80) >> 5)
            meter_name = _ZWAVE_METER_TYPES.get(meter_type, f"type_{meter_type}")
            name, unit = _ZWAVE_METER_SCALES.get(meter_type, {}).get(
                scale,
                _ZWAVE_METER_SCALES.get(1 if meter_type == 0 else meter_type, {}).get(
                    scale, ("meter_value", "1")
                ),
            )
            facts.update(
                meter_type=meter_type,
                meter_type_name=meter_name,
                scale=scale,
                precision=precision,
                rate_type=(info >> 5) & 0x03,
                value=value,
                **{name: value},
            )
            measure(name, unit, value)
    elif cc == 0x32 and command == 0x04 and len(params) >= 2:
        info = params[0]
        facts.update(
            meter_type=info & 0x1F,
            meter_type_name=_ZWAVE_METER_TYPES.get(info & 0x1F, f"type_{info & 0x1F}"),
            scale_supported=params[1],
            supports_reset=bool(info & 0x80),
        )
    elif cc == 0x80 and command == 0x03 and params:
        raw = params[0]
        if raw <= 100 or raw == 0xFF:
            level = 0 if raw == 0xFF else raw
            facts.update(battery_level=level, battery_pct=level, battery_low=raw == 0xFF)
            measure("battery_pct", "%", level)
    elif cc == 0x25 and command == 0x03 and params:
        level = params[0]
        state = "on" if level else "off"
        facts.update(switch_on=bool(level), state=state, switch_state=state, level=level)
        if len(params) >= 3:
            facts.update(target_on=bool(params[1]), duration=params[2])
    elif cc == 0x30 and command == 0x03 and params:
        level = params[0]
        state = "on" if level else "off"
        facts.update(sensor_on=bool(level), state=state, sensor_state=state)
        if len(params) >= 2:
            facts["sensor_type"] = params[1]
    elif cc == 0x43 and command == 0x03 and len(params) >= 3:
        setpoint_type = params[0] & 0x0F
        parsed = _zwave_float(params[1:])
        if parsed is not None:
            value, precision, scale = parsed
            name = _ZWAVE_SETPOINTS.get(setpoint_type, f"setpoint_{setpoint_type}")
            unit = "°F" if scale else "°C"
            key = f"{name}_setpoint_{'F' if scale else 'C'}"
            measure_key = "setpoint_F" if scale else "setpoint_C"
            facts.update(
                setpoint_type=setpoint_type,
                setpoint_name=name,
                precision=precision,
                scale=scale,
                value=value,
                **{key: value, measure_key: value},
            )
            if not scale:
                facts["temperature_C"] = value
            measure(measure_key, unit, value)
    elif cc == 0x43 and command == 0x04 and params:
        types = []
        for i, byte in enumerate(params):
            for bit in range(8):
                if byte & (1 << bit):
                    types.append(i * 8 + bit)
        facts["setpoint_types"] = types
    elif cc == 0x71 and command == 0x05 and len(params) >= 2:
        facts.update(alarm_type=params[0], alarm_level=params[1])
        if len(params) >= 7:
            num_params = params[6] & 0x1F
            facts.update(
                notification_status=params[3],
                notification_type=params[4],
                notification_event=params[5],
                event_parameter_count=num_params,
                sequence_present=bool(params[6] & 0x80),
            )
            if len(params) >= 7 + num_params:
                facts["event_parameters_hex"] = params[7 : 7 + num_params].hex()
            if params[6] & 0x80 and len(params) >= 8 + num_params:
                facts["sequence_number"] = params[7 + num_params]
    return facts, measurements


# zwave-js SecurityCommand / Security2Command encapsulation values. Security
# command classes also carry clear signalling (scheme, nonce, KEX, supported).
_ZWAVE_ENCAPSULATION_COMMANDS = {
    0x98: frozenset({0x81, 0xC1}),
    0x9F: frozenset({0x03}),
}


def _zwave_route(body, *, classic3=False):
    """Read a G.9959 routed MPDU routing header from bytes after destination."""
    if len(body) < 3:
        return None
    flags = body[0]
    direction = "inbound" if flags & 1 else "outbound"
    routed_ack = bool(flags & 2)
    routed_error = bool(flags & 4)
    has_extension = bool(flags & 8)
    hop_raw = body[1] & 0x0F
    hop = (hop_raw + 1) % 16 if direction == "inbound" else hop_raw
    count = body[1] >> 4
    if not 1 <= count <= 4 or len(body) < 2 + count:
        return None
    repeaters = list(body[2 : 2 + count])
    facts = {
        "direction": direction,
        "routed_ack": routed_ack,
        "routed_error": routed_error,
        "hop": hop,
        "repeaters": repeaters,
    }
    if routed_error:
        facts["failed_hop"] = (flags >> 4) & 0x0F
    else:
        facts["speed_modified"] = bool(flags & 0x10)
    offset = 2 + count
    if classic3:
        if len(body) <= offset:
            return None
        facts["destination_wakeup"] = bool(body[offset])
        offset += 1
    if has_extension:
        if len(body) <= offset:
            return None
        preamble = body[offset]
        offset += 1
        ext_len = preamble >> 4
        ext_type = preamble & 0x0F
        if len(body) < offset + ext_len:
            return None
        ext = body[offset : offset + ext_len]
        offset += ext_len
        facts["routing_extension_type"] = ext_type
        if ext_type == 0 and ext:
            facts["destination_wakeup"] = (
                "1000ms" if ext[0] & 0x40 else "250ms" if ext[0] & 0x20 else None
            )
        elif ext_type == 1:
            facts["repeater_rssi_raw"] = list(ext[:count])
            facts["repeater_rssi"] = [-(b & 0x7F) if b & 0x80 else b for b in ext[:count]]
    return facts, body[offset:]


def read(iq, rate, mode):
    yield from _read(iq, rate, mode)


def read_counted(iq, rate, mode, *, owned=None, **options):
    """Return RAMSES II rows and sum8 verdicts with onsets in owned [first, stop) samples."""
    if mode not in COUNTED_MODES:
        raise ValueError("no check totals for this home protocol")
    if owned is not None and not 0 <= owned[0] <= owned[1] <= len(iq):
        raise ValueError("invalid RAMSES II sample interval")
    counts = Counter()
    rows = list(_read(iq, rate, mode, ramses_counts=counts, ramses_owned=owned, **options))
    return rows, (counts["passed"], counts["failed"])


def _read(iq, rate, mode, *, ramses_counts=None, ramses_owned=None):
    if mode not in MODES:
        raise ValueError("unknown home protocol")
    if mode == "x3d":
        yield from listen_tones.x3d(iq, rate)
        return
    if ramses_counts is None:
        ramses_counts = Counter()
    for delay, frame, baud in frames(
        iq, rate, mode, ramses_counts=ramses_counts, ramses_owned=ramses_owned
    ):
        b = frame.wire
        data = fields(
            "ramses2" if mode == "ramses2" else "zwave_r2",
            {"frame_hex": b.hex(), "variant": frame.mode, "symbol_rate": baud},
        )
        if mode == "ramses2":
            data.update(
                type=frame.message,
                header=b[0],
                address_mode=b[0] >> 2 & 3,
                parameter_flags=b[0] & 3,
            )
            _describe(data)
            check = "sum8 " + frame.mode
        else:
            stop = -2 if frame.mode == "R3" else -1
            check = "CRC-16/AUG-CCITT" if stop == -2 else "XOR-8"
            body = b[9:stop]
            header_type = b[5] & 15
            routed_flag = bool(b[5] & 128)
            data.update(
                layout="home, source, flags, sequence, length, destination, body, " + check,
                frame_type=header_type,
                routed=routed_flag,
                ack_requested=bool(b[5] & 64),
                low_power=bool(b[5] & 32),
                sequence=b[6] & 15,
                length=b[7],
                body_hex=body.hex(),
            )
            data["parties"] = [
                {"scheme": "zwave", "value": f"{data['home']}/{b[i]}", "role": role}
                for i, role in ((4, "sender"), (8, "receiver"))
            ]
            if header_type != 3 and (header_type in (1, 4) or routed_flag):
                payload = None
                if routed_flag or header_type == 4:
                    route = _zwave_route(body, classic3=frame.mode == "R3")
                    if route is not None:
                        route_facts, payload = route
                        data.update(route_facts)
                else:
                    payload = body
                if payload is not None:
                    data["payload_hex"] = payload.hex()
                    if len(payload) >= 2:
                        command_class, command = payload[0], payload[1]
                        parameters = payload[2:]
                        data.update(
                            command_class=command_class,
                            command=command,
                            parameters_hex=parameters.hex(),
                        )
                        if command in _ZWAVE_ENCAPSULATION_COMMANDS.get(command_class, ()):
                            # S0/S2 encapsulates an encrypted command. Keep only
                            # the clear MAC and security outer header.
                            data.update(
                                encrypted=True,
                                header_only=True,
                                body_encrypted=True,
                            )
                            for key in (
                                "frame_hex",
                                "body_hex",
                                "parameters_hex",
                                "payload_hex",
                            ):
                                data.pop(key, None)
                        else:
                            facts, readings = _zwave_command_class(
                                command_class, command, parameters
                            )
                            data.update(facts)
                            if readings:
                                data["measurements"] = readings
        yield delay, check, data
    # A primary verdict, including a failed checksum, already owns its trial.
    if mode == "ramses2" and not any(ramses_counts.values()):
        for delay, check, data in listen_tones.ramses(
            iq, rate, counts=ramses_counts, owned=ramses_owned
        ):
            if check:
                _describe(data)
            yield delay, check, data
