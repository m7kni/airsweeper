"""G.9959 MAC headers, evofw3 serial framing and external Delta Dore reports."""

from collections import Counter
from datetime import date, datetime

from airsweeper import listen_tones
from airsweeper.detectors.srd import RAMSES_MESSAGES
from airsweeper.listen_fields import fields
from airsweeper.listen_sensors import external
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
    17: ("modulation_pct", "%"),
    18: ("ch_pressure_bar", "bar"),
    19: ("dhw_flow_l_min", "l/min"),
    25: ("boiler_temperature_C", "°C"),
    26: ("dhw_temperature_C", "°C"),
    27: ("outdoor_temperature_C", "°C"),
    28: ("return_temperature_C", "°C"),
}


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
    elif opcode == "3220" and n == 5 and not body[1] & 15:
        word = int.from_bytes(body[1:], "big")
        if not word.bit_count() % 2:
            kind, data_id = body[1] >> 4 & 7, body[2]
            facts["opentherm"] = {"index": body[0], "message_type": kind, "data_id": data_id}
            if (
                kind in (4, 5)
                and data_id in _OPENTHERM
                and body[3:] != b"\x19\x80"
                and (data_id not in (18, 19, 25, 26, 27, 28) or body[3:] != b"\x47\xab")
            ):
                name, unit = _OPENTHERM[data_id]
                measure(name, unit, _signed(body[3:]) / 256)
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
        yield from external(iq, rate, "DeltaDore-X3D")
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
            if body[:1] in (b"\x98", b"\x9f"):
                continue
            if b[5] & 15 == 1 and not b[5] & 128 and len(body) >= 2:
                data.update(command_class=body[0], command=body[1], parameters_hex=body[2:].hex())
            data.update(
                layout="home, source, flags, sequence, length, destination, body, " + check,
                frame_type=b[5] & 15,
                routed=bool(b[5] & 128),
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
        yield delay, check, data
    # A primary verdict, including a failed checksum, already owns its trial.
    if mode == "ramses2" and not any(ramses_counts.values()):
        for delay, check, data in listen_tones.ramses(
            iq, rate, counts=ramses_counts, owned=ramses_owned
        ):
            if check:
                _describe(data)
            yield delay, check, data
