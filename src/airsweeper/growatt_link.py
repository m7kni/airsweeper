"""Growatt inverter radio link over 9,600-baud Si443x framing, plus Si443x packet formatting.

Outer radio framing follows Silicon Labs AN440 and RadioHead RH_RF22: alternating preamble,
sync word 0x2DD4, either four header octets plus length (9,600 baud), length without header
octets (4,800 baud), or fixed length (4,800 baud), followed by big-endian CRC-16/BUYPASS.

The Growatt inverter radio link (ShineLink / ShineRFStick family) sends a masked message across
one or more ordered 9,600-baud parts sharing the same four-byte radio header. Removing the
repeating ten-byte XOR mask ``GROWATTRF.`` yields a header starting with ``RF``, a sequence byte,
three protocol bytes, a twenty-byte device serial region that is discarded at once, a payload, and
a trailing big-endian CRC-16/MODBUS (RevEng catalogue: polynomial 0x8005 reflected as 0xA001,
initial value 0xFFFF).

Input register positions, widths and scales follow Growatt Inverter Modbus RTU Protocol II
(V1.20 and V1.24, Storage SPA function 04 input register ranges 1000..1124, 1125..1249 and
2000..2124 mirroring 0..124). Only registers verified against published tables and cross-field
physical checks are reported.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import cache

import numpy as np

from airsweeper.channel import Channel, percentile
from airsweeper.detectors import srd
from airsweeper.model import Candidate, Span

PRODUCT = "Growatt inverter radio link"
MASK = b"GROWATTRF."
_MASKED_RF = bytes((ord("R") ^ MASK[0], ord("F") ^ MASK[1]))
_MODBUS_FLAGS = b"\x01\x00\x10"
SERIAL_START = 6
SERIAL_END = 26
MIN_MESSAGE_BYTES = SERIAL_END + 2
MAX_PARTS = 8
MAX_MESSAGE_BYTES = 2048
MAX_PART_GAP_S = 1.5
MAX_SPAN_S = 6.0
HISTORY_SECONDS = 6

RADIO_CHECK = "CRC-16/BUYPASS"
GROWATT_CHECK = "CRC-16/BUYPASS and CRC-16/MODBUS"
_LAYOUT_4HDR = "four header octets, length, body, big-endian CRC"
_LAYOUT_NOHDR = "length, body, big-endian CRC"
_LAYOUT_FIXED = "post-sync body, big-endian CRC"
_LAYOUT_GROWATT = "four header octets, length, masked parts, RF header, CRC-16/MODBUS"


@dataclass(frozen=True, slots=True)
class _RegisterSpec:
    name: str
    register: int
    words: int
    signed: bool
    scale: float
    decimals: int
    unit: str
    low: float
    high: float


# Proven Growatt SPA Modbus Function 04 input registers (Protocol II V1.20 / V1.24).
_REGISTERS: tuple[_RegisterSpec, ...] = (
    # Battery and BMS block (1000..1249)
    _RegisterSpec("battery_discharge_power", 1009, 2, False, 0.1, 1, "W", 0.0, 50_000.0),
    _RegisterSpec("battery_soc", 1014, 1, False, 1.0, 0, "%", 0.0, 100.0),
    _RegisterSpec("local_load_power", 1037, 2, False, 0.1, 1, "W", 0.0, 100_000.0),
    _RegisterSpec("battery_temperature", 1040, 1, True, 0.1, 1, "°C", -40.0, 100.0),
    _RegisterSpec("grid_import_energy_today", 1044, 2, False, 0.1, 1, "kWh", 0.0, 1e8),
    _RegisterSpec("grid_import_energy_total", 1046, 2, False, 0.1, 1, "kWh", 0.0, 1e8),
    _RegisterSpec("grid_export_energy_today", 1048, 2, False, 0.1, 1, "kWh", 0.0, 1e8),
    _RegisterSpec("grid_export_energy_total", 1050, 2, False, 0.1, 1, "kWh", 0.0, 1e8),
    _RegisterSpec("battery_discharge_energy_today", 1052, 2, False, 0.1, 1, "kWh", 0.0, 1e8),
    _RegisterSpec("battery_discharge_energy_total", 1054, 2, False, 0.1, 1, "kWh", 0.0, 1e8),
    _RegisterSpec("battery_charge_energy_today", 1056, 2, False, 0.1, 1, "kWh", 0.0, 1e8),
    _RegisterSpec("battery_charge_energy_total", 1058, 2, False, 0.1, 1, "kWh", 0.0, 1e8),
    _RegisterSpec("local_load_energy_today", 1060, 2, False, 0.1, 1, "kWh", 0.0, 1e8),
    _RegisterSpec("local_load_energy_total", 1062, 2, False, 0.1, 1, "kWh", 0.0, 1e8),
    _RegisterSpec("battery_voltage", 1087, 1, False, 0.01, 2, "V", 10.0, 1000.0),
    _RegisterSpec("battery_current", 1088, 1, True, 0.01, 2, "A", -500.0, 500.0),
    _RegisterSpec("battery_remaining_capacity", 1091, 1, False, 0.01, 2, "Ah", 0.0, 1000.0),
    _RegisterSpec("battery_full_capacity", 1092, 1, False, 0.01, 2, "Ah", 1.0, 1000.0),
    _RegisterSpec("battery_cell_voltage_delta", 1094, 1, False, 1.0, 0, "mV", 0.0, 1000.0),
    _RegisterSpec("battery_cycle_count", 1095, 1, False, 1.0, 0, "cycles", 0.0, 65_535.0),
    _RegisterSpec("battery_soh", 1096, 1, False, 1.0, 0, "%", 0.0, 100.0),
    _RegisterSpec("battery_charge_voltage_target", 1097, 1, False, 0.01, 2, "V", 10.0, 1000.0),
    _RegisterSpec("battery_cell_voltage_max", 1108, 1, False, 0.001, 3, "V", 2.0, 4.5),
    _RegisterSpec("battery_cell_voltage_min", 1109, 1, False, 0.001, 3, "V", 2.0, 4.5),
    _RegisterSpec("ac_charge_energy_today", 1124, 2, False, 0.1, 1, "kWh", 0.0, 1e8),
    _RegisterSpec("ac_charge_energy_total", 1126, 2, False, 0.1, 1, "kWh", 0.0, 1e8),
    _RegisterSpec("system_energy_today", 1137, 2, False, 0.1, 1, "kWh", 0.0, 1e8),
    _RegisterSpec("system_energy_total", 1139, 2, False, 0.1, 1, "kWh", 0.0, 1e8),
    _RegisterSpec("self_consumption_energy_today", 1141, 2, False, 0.1, 1, "kWh", 0.0, 1e8),
    _RegisterSpec("self_consumption_energy_total", 1143, 2, False, 0.1, 1, "kWh", 0.0, 1e8),
    _RegisterSpec("battery_cell_temperature_max", 1206, 1, True, 0.1, 1, "°C", -40.0, 100.0),
    _RegisterSpec("battery_cell_temperature_min", 1207, 1, True, 0.1, 1, "°C", -40.0, 100.0),
    # Inverter AC and thermal block (2000..2124, SPA mirror of 0..124)
    _RegisterSpec("ac_output_power", 2035, 2, False, 0.1, 1, "W", 0.0, 100_000.0),
    _RegisterSpec("grid_frequency", 2037, 1, False, 0.01, 2, "Hz", 45.0, 65.0),
    _RegisterSpec("ac_voltage", 2038, 1, False, 0.1, 1, "V", 80.0, 300.0),
    _RegisterSpec("ac_current", 2039, 1, False, 0.1, 1, "A", 0.0, 200.0),
    _RegisterSpec("ac_output_energy_today", 2053, 2, False, 0.1, 1, "kWh", 0.0, 1e8),
    _RegisterSpec("ac_output_energy_total", 2055, 2, False, 0.1, 1, "kWh", 0.0, 1e8),
    _RegisterSpec("operating_time_total", 2057, 2, False, 0.5, 1, "s", 0.0, 1e10),
    _RegisterSpec("inverter_temperature", 2093, 1, True, 0.1, 1, "°C", -40.0, 120.0),
    _RegisterSpec("ipm_temperature", 2094, 1, True, 0.1, 1, "°C", -40.0, 120.0),
    _RegisterSpec("boost_temperature", 2095, 1, True, 0.1, 1, "°C", -40.0, 120.0),
    _RegisterSpec("dc_bus_voltage_positive", 2098, 1, False, 0.1, 1, "V", 0.0, 1000.0),
    _RegisterSpec("dc_bus_voltage_negative", 2099, 1, False, 0.1, 1, "V", 0.0, 1000.0),
)


@cache
def _modbus_table() -> tuple[int, ...]:
    table = []
    for value in range(256):
        for _ in range(8):
            value = (value >> 1) ^ 0xA001 if value & 1 else value >> 1
        table.append(value)
    return tuple(table)


def modbus_crc(data: bytes) -> int:
    """Return CRC-16/MODBUS (reflected polynomial 0xA001, initial value 0xFFFF)."""
    table = _modbus_table()
    crc = 0xFFFF
    for byte in data:
        crc = (crc >> 8) ^ table[(crc ^ byte) & 0xFF]
    return crc


def _unmask(data: bytes) -> bytes:
    mask = MASK
    return bytes(byte ^ mask[i % 10] for i, byte in enumerate(data))


def _carries_serial(body: bytes) -> bool:
    """Whether an unmatched part begins with Growatt's masked RF header and serial region."""
    if len(body) <= SERIAL_START or body[:2] != _MASKED_RF:
        return False
    prefix = _unmask(body[: min(len(body), SERIAL_END)])
    if prefix[3:6] == _MODBUS_FLAGS:
        return True
    if len(prefix) < SERIAL_END:
        return False
    # Accept printable ASCII or NUL padding in the 20-byte serial span even if flags vary.
    return all(b == 0 or 0x20 <= b <= 0x7E for b in prefix[SERIAL_START:SERIAL_END]) and any(
        0x30 <= b <= 0x7E for b in prefix[SERIAL_START:SERIAL_END]
    )


def _parse_registers(payload: bytes) -> dict[int, int]:
    """Parse Growatt Modbus Function 04 input register blocks from the post-serial payload."""
    if len(payload) < 11 or payload[0] != 0x04:
        return {}
    block_count = int.from_bytes(payload[9:11], "big")
    if not 1 <= block_count <= 16:
        return {}
    pos = 11
    registers: dict[int, int] = {}
    for _ in range(block_count):
        if pos + 4 > len(payload):
            return {}
        start = int.from_bytes(payload[pos : pos + 2], "big")
        end = int.from_bytes(payload[pos + 2 : pos + 4], "big")
        pos += 4
        if end < start or end - start + 1 > 512:
            return {}
        count = end - start + 1
        if pos + 2 * count > len(payload):
            return {}
        for offset in range(count):
            registers[start + offset] = int.from_bytes(
                payload[pos + 2 * offset : pos + 2 * offset + 2], "big"
            )
        pos += 2 * count
    return registers if pos == len(payload) else {}


def _measurements(registers: Mapping[int, int]) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    for spec in _REGISTERS:
        if spec.words == 1:
            if spec.register not in registers:
                continue
            raw = registers[spec.register]
            if spec.signed and raw >= 0x8000:
                raw -= 0x10000
        else:
            if spec.register not in registers or spec.register + 1 not in registers:
                continue
            raw = (registers[spec.register] << 16) | registers[spec.register + 1]
            if spec.signed and raw >= 0x80000000:
                raw -= 0x100000000
        value: int | float = raw if spec.decimals == 0 else round(raw * spec.scale, spec.decimals)
        if spec.low <= value <= spec.high:
            out.append({"name": spec.name, "value": value, "unit": spec.unit})
    return out


def _decode_message(joined: bytes) -> dict[str, object] | None:
    """Unmask a candidate Growatt message, verify header and CRC-16/MODBUS, drop serials."""
    if not MIN_MESSAGE_BYTES <= len(joined) <= MAX_MESSAGE_BYTES or joined[:2] != _MASKED_RF:
        return None
    plain = _unmask(joined)
    if modbus_crc(plain[:-2]) != int.from_bytes(plain[-2:], "big"):
        return None
    # Drop the 20-byte serial span (bytes[6:26]) immediately; keep only header metadata and payload.
    sequence = plain[2]
    flags = plain[3:6]
    payload = plain[SERIAL_END:-2]
    message_bytes = len(plain)
    del plain
    data: dict[str, object] = {
        "product": PRODUCT,
        "layout": _LAYOUT_GROWATT,
        "variant": "growatt",
        "sequence": sequence,
        "payload_bytes": message_bytes,
    }
    if flags == _MODBUS_FLAGS and (readings := _measurements(_parse_registers(payload))):
        data["measurements"] = readings
    return data


def _single_row(frame: srd._Frame, baud: float, *, redact: bool = False) -> dict[str, object]:
    wire = frame.wire
    start = 5 if frame.mode == "length" else 1 if frame.mode == "no-header" else 0
    layout = _LAYOUT_4HDR if start == 5 else _LAYOUT_NOHDR if start == 1 else _LAYOUT_FIXED
    body = wire[start:-2]
    data: dict[str, object] = {
        "layout": layout,
        "variant": frame.mode,
        "symbol_rate": baud,
        "body_length": len(body),
        "check_hex": wire[-2:].hex(),
    }
    if not redact:
        data["frame_hex"] = wire.hex()
        data["body_hex"] = body.hex()
    if start:
        data["length"] = wire[start - 1]
    if start == 5:
        data["header_hex"] = wire[:4].hex()
    return data


def _air_seconds(wire_bytes: int, baud: float) -> float:
    # 16 alternating preamble bits + 16-bit sync word + wire octets.
    return (32 + 8 * wire_bytes) / baud


def assemble(
    parts: Sequence[tuple[float, srd._Frame, float]],
) -> Iterator[tuple[float, str, dict[str, object]]]:
    """Join ordered 9,600-baud Growatt parts by radio header; pass other Si443x frames through."""
    ordered = sorted(parts, key=lambda item: item[0])
    by_header: dict[bytes, list[tuple[float, srd._Frame, float]]] = {}
    passthrough: list[tuple[float, str, dict[str, object]]] = []
    for delay, frame, baud in ordered:
        if frame.mode == "length" and 9400.0 <= baud <= 9800.0 and len(frame.wire) >= 7:
            by_header.setdefault(frame.wire[:4], []).append((delay, frame, baud))
        else:
            passthrough.append((delay, RADIO_CHECK, _single_row(frame, baud)))

    emitted: list[tuple[float, str, dict[str, object]]] = list(passthrough)
    for header, group in by_header.items():
        index = 0
        count = len(group)
        while index < count:
            first_delay, first_frame, first_baud = group[index]
            first_body = first_frame.wire[5:-2]
            matched = False
            if first_body[:2] == _MASKED_RF:
                chunks = bytearray()
                prev_delay = first_delay
                for stop in range(index, min(count, index + MAX_PARTS)):
                    part_delay, part_frame, part_baud = group[stop]
                    if stop > index and (
                        part_delay - prev_delay > MAX_PART_GAP_S
                        or part_delay - first_delay > MAX_SPAN_S
                    ):
                        break
                    part_body = part_frame.wire[5:-2]
                    if len(chunks) + len(part_body) > MAX_MESSAGE_BYTES:
                        break
                    chunks.extend(part_body)
                    prev_delay = part_delay
                    if decoded := _decode_message(bytes(chunks)):
                        end_s = part_delay + _air_seconds(len(part_frame.wire), part_baud)
                        decoded["symbol_rate"] = first_baud
                        decoded["header_hex"] = header.hex()
                        decoded["parts"] = stop - index + 1
                        decoded["duration_s"] = round(max(0.0, end_s - first_delay), 4)
                        emitted.append((first_delay, GROWATT_CHECK, decoded))
                        index = stop + 1
                        matched = True
                        break
            if not matched:
                redact = _carries_serial(first_body)
                emitted.append(
                    (first_delay, RADIO_CHECK, _single_row(first_frame, first_baud, redact=redact))
                )
                index += 1

    emitted.sort(key=lambda item: item[0])
    yield from emitted


def _si443x_frames(iq: np.ndarray, rate: int) -> list[tuple[float, srd._Frame, float]]:
    if len(iq) < rate * 0.002:
        return []
    spans = (Span(0, len(iq) / rate),)
    candidate = Candidate(0, -rate // 2, rate // 2, 0, 1, 1, 1, spans)
    x = np.asarray(iq, np.complex64)
    power = abs(x[:: max(1, rate // 10000)]) ** 2
    noise = float(percentile(power, 10))
    if noise and percentile(power, 90) < 2 * noise:
        noise = 0.0
    channel = Channel(candidate, rate, x, spans, noise)
    limit = 0.25 * rate
    default = [
        b
        for b in sorted(srd._bursts(channel, pad_s=0.001, maximum=None), key=lambda b: b.start_s)
        if np.median(abs(b.track)) <= limit
    ]
    background = [
        b
        for b in sorted(
            srd._bursts(channel, background=True, pad_s=0.001, maximum=None),
            key=lambda b: b.start_s,
        )
        if np.median(abs(b.track)) <= limit
    ]
    specs = tuple(spec for spec in srd.MODES if spec.type == "si443x")
    found: list[tuple[float, srd._Frame, float]] = []
    for spec in specs:
        filtered_4800 = spec.baud == 4800 and rate > 120_000
        for burst in (*default, *background):
            if burst.track.size < 70 * rate / spec.baud:
                continue
            for frame, baud in srd._fixed(burst, rate, spec):
                if not frame.checked or not frame.wire:
                    continue
                lead = burst.lead_s if filtered_4800 and burst.lead_s >= 0.0005 else 0.0
                delay = max(0.0, burst.start_s - lead + frame.onset / baud)
                if any(
                    prior.wire == frame.wire and abs(delay - at) < 0.005 for at, prior, _ in found
                ):
                    continue
                found.append((float(delay), frame, float(baud)))
    found.sort(key=lambda item: item[0])
    return found


def read(iq: np.ndarray, rate: int) -> Iterator[tuple[float, str, dict[str, object]]]:
    """Read Si443x packets and reassemble Growatt inverter radio link messages."""
    yield from assemble(_si443x_frames(iq, rate))
