"""Recover public STD-C signalling from a tuned, recorded channel.

Soft acquisition and frame recovery adapted from the owner's weak-signal
prototype. Only checked public fields leave this module.

Wire format cross-checks (no code used): SatDump 9fee0793c7d42bea2d401d330422e18c33c126fa,
plugins/inmarsat_support/stdc/decode_utils.cpp (marker, rows and whitening table),
module_stdc_decoder.cpp (convolutional taps), packets_structs.h (56-107 for lengths
and checksum, 598-696 for EGC headers), pkt_parser.cpp (47-48 for padding) and
pkt_structs.cpp (513-514 for coastal service, get_address_length for sizes);
cropinghigh/inmarsatc cda1242e79981d71cd8608e971c8dbc691942b10,
inmarsatc_decoder.cpp (public whitening sequence).
"""

import math
from functools import cache
from math import ceil, gcd
from typing import Any

import numpy as np
from scipy import fft, signal

_BAUD = 1200
_SPS = 8
_RATE = _BAUD * _SPS
_ROWS = 64
_COLUMNS = 162
_SYMBOLS = _ROWS * _COLUMNS
_FRAME_S = _SYMBOLS / _BAUD
# The unique word is sent twice per row; only the data columns are interleaved.
_MARKER = 2 * np.unpackbits(np.frombuffer(bytes.fromhex("07eacdda4e2f28c2"), "u1")).astype(int) - 1
_ROW_ORDER = (23 * np.arange(_ROWS)) % _ROWS
_POLYNOMIALS = (0o133, 0o171)

# EGC service/address lengths and presentation helpers (RTCM/Inmarsat-C STD-C).
_EGC_ADDRESS = {
    0x00: 3,
    0x02: 5,
    0x04: 7,
    0x11: 4,
    0x13: 6,
    0x14: 7,
    0x23: 6,
    0x24: 7,
    0x31: 4,
    0x33: 6,
    0x34: 7,
    0x44: 7,
    0x72: 5,
    0x73: 6,
}
_EGC_SERVICES = {
    0x00: ("System, All ships (general call)", "system"),
    0x02: ("FleetNET, Group Call", "FleetNET"),
    0x04: (
        "SafetyNET, Navigational, Meteorological or Piracy Warning to a Rectangular Area",
        "SafetyNET",
    ),
    0x11: ("System, Inmarsat System Message", "system"),
    0x13: ("SafetyNET, Navigational, Meteorological or Piracy Coastal Warning", "SafetyNET"),
    0x14: ("SafetyNET, Shore-to-Ship Distress Alert to Circular Area", "SafetyNET"),
    0x23: ("System, EGC System Message", "system"),
    0x24: (
        "SafetyNET, Navigational, Meteorological or Piracy Warning to a Circular Area",
        "SafetyNET",
    ),
    0x31: (
        "SafetyNET, NAVAREA/METAREA Warning, MET Forecast or Piracy Warning to NAVAREA/METAREA",
        "SafetyNET",
    ),
    0x33: ("System, Download Group Identity", "system"),
    0x34: ("SafetyNET, SAR Coordination to a Rectangular Area", "SafetyNET"),
    0x44: ("SafetyNET, SAR Coordination to a Circular Area", "SafetyNET"),
    0x72: ("FleetNET, Chart Correction Service", "FleetNET"),
    0x73: ("SafetyNET, Chart Correction Service for Fixed Areas", "SafetyNET"),
}
_CHANNEL_TYPES = {1: "NCS", 2: "LES TDM", 3: "Joint NCS and TDM", 4: "ST-BY NCS"}
_SHORT_SERVICES = (
    "MaritimeDistressAlerting",
    "SafetyNet",
    "InmarsatC",
    "StoreFwd",
    "HalfDuplex",
    "FullDuplex",
    "ClosedNetwork",
    "FleetNet",
)
_FULL_SERVICES = (
    "MaritimeDistressAlerting",
    "SafetyNet",
    "InmarsatC",
    "StoreFwd",
    "HalfDuplex",
    "FullDuplex",
    "ClosedNetwork",
    "FleetNet",
    "PrefixSF",
    "LandMobileAlerting",
    "AeroC",
    "ITA2",
    "DATA",
    "BasicX400",
    "EnhancedX400",
    "LowPowerCMES",
)
_NAV_COORDINATORS = {
    1: "United Kingdom",
    2: "France",
    3: "Spain",
    4: "United States of America (East)",
    5: "Brazil",
    6: "Argentina",
    7: "South Africa",
    8: "India",
    9: "Pakistan",
    10: "Australia",
    11: "Japan",
    12: "United States of America (West)",
    13: "Russian Federation",
    14: "New Zealand",
    15: "Chile",
    16: "Peru",
    17: "Canada",
    18: "Canada",
    19: "Norway",
    20: "Russian Federation",
    21: "Russian Federation",
}
_COASTAL_SUBJECTS = {
    "A": "navigational-warnings",
    "L": "other-navigational-warnings",
    "B": "meteorological-warnings",
    "E": "meteorological-forecasts",
}

# Acquisition bounds, not format constants.
_CARRIER_HZ = 1200
_STEP_S = 24
_MARGIN_S = 2


@cache
def _filters():
    channel = signal.firwin(97, _CARRIER_HZ + _BAUD * 0.8, fs=_RATE)
    t = np.arange(-8 * _SPS, 8 * _SPS + 1) / _SPS
    alpha = 0.6
    rrc = np.empty_like(t)
    nz = t != 0
    u = t[nz]
    rrc[nz] = (
        np.sin(np.pi * u * (1 - alpha)) + 4 * alpha * u * np.cos(np.pi * u * (1 + alpha))
    ) / (np.pi * u * (1 - (4 * alpha * u) ** 2))
    rrc[~nz] = 1 - alpha + 4 * alpha / np.pi
    return channel, rrc


def _carrier(samples):
    """Find BPSK's doubled carrier in overlapping short spectra and fit its drift."""
    size = 2 * _RATE
    nfft = fft.next_fast_len(4 * size)
    bins = np.arange(
        -round(2 * _CARRIER_HZ * nfft / _RATE), round(2 * _CARRIER_HZ * nfft / _RATE) + 1
    )
    window = np.hanning(size)
    times, peaks = [], []
    for at in range(0, len(samples) - size + 1, size // 2):
        power = np.abs(fft.fft(samples[at : at + size] ** 2 * window, nfft)[bins])
        peak = int(power.argmax())
        if power[peak] > 5.5 * np.median(power):
            times.append((at + size / 2) / _RATE)
            peaks.append(bins[peak] * _RATE / (2 * nfft))
    if len(peaks) < 3:
        return None
    hz = np.array(peaks)
    use = np.abs(hz - np.median(hz)) < 30
    if np.count_nonzero(use) < 3:
        return None
    return np.polyfit(np.array(times)[use], hz[use], min(2, np.count_nonzero(use) - 2))


def _soft(iq, rate):
    factor = gcd(rate, _RATE)
    up, down = _RATE // factor, rate // factor
    if rate == _RATE:
        base = iq
    elif max(up, down) <= 512:
        base = signal.resample_poly(iq, up, down)
    else:
        # An unusual clock rate can give a very long polyphase filter.
        base = signal.resample(iq, round(len(iq) * _RATE / rate))
    if not np.isfinite(base).all():
        return None
    scale = np.max(np.abs(base))
    if not scale:
        return None
    channel, rrc = _filters()
    base = signal.convolve(base / scale, channel, mode="same")
    drift = _carrier(base)
    if drift is None:
        return None
    t = np.arange(len(base)) / _RATE
    phase = 2 * np.pi * np.polyval(np.polyint(drift), t)
    matched = signal.convolve(base * np.exp(-1j * phase), rrc, mode="same")

    # Measure the symbol clock in the power envelope. Fit the phase rather
    # than assuming the sample and transmitter clocks run at the same speed.
    clock = (np.abs(matched) ** 2) * np.exp(-2j * np.pi * np.arange(len(t)) / _SPS)
    size = 4 * _RATE
    starts = np.arange(0, len(clock) - size + 1, _RATE)
    angles = np.unwrap([np.angle(clock[at : at + size].sum()) for at in starts])
    slope, origin = np.polyfit((starts + size / 2) / _RATE, angles, 1)
    clock_hz = _BAUD + slope / (2 * np.pi)
    k = np.arange(-1, ceil(t[-1] * clock_hz) + 2)
    stamp = (k - origin / (2 * np.pi)) / clock_hz
    stamp = stamp[(stamp >= 0) & (stamp <= t[-1])]
    symbols = np.interp(stamp, t, matched)
    phase = np.unwrap(np.angle(np.convolve(symbols**2, np.hanning(121), "same"))) / 2
    return stamp, (symbols * np.exp(-1j * phase)).real


def _starts(soft, trials):
    """Correlate just the two marker columns before attempting a soft decode."""
    count = len(soft) - _SYMBOLS + 1
    if count <= 0:
        return []
    pairs = np.sign(soft[:-1]) + np.sign(soft[1:])
    score = np.zeros(count)
    for row, bit in enumerate(_MARKER):
        pos = row * _COLUMNS
        score += bit * pairs[pos : pos + count]
    # A fit with a few wrong symbols is useful; a clock or tone alone is not.
    weight = np.abs(score)
    peaks, _ = signal.find_peaks(np.r_[0, weight, 0], height=72, distance=_COLUMNS // 2)
    peaks -= 1
    return sorted(peaks[np.argsort(weight[peaks])[-trials:]])


@cache
def _trellis():
    # Each after-state has two predecessors distinguished by the oldest bit.
    state = np.arange(64)
    bit = state >> 5
    prev = ((state & 31) << 1).astype(np.intp)
    words = (bit * 64 + prev).tolist()
    output = np.array(
        [
            [
                [1 - 2 * (((word | old) & tap).bit_count() & 1) for tap in _POLYNOMIALS]
                for word in words
            ]
            for old in (0, 1)
        ],
        dtype=float,
    )
    return prev, bit, output


def _viterbi(soft):
    prev, bit, output = _trellis()
    metric = np.zeros(64)
    pairs = soft.reshape(-1, 2)
    branch0 = pairs[:, 0, None] * output[0, :, 0] + pairs[:, 1, None] * output[0, :, 1]
    branch1 = pairs[:, 0, None] * output[1, :, 0] + pairs[:, 1, None] * output[1, :, 1]
    route = np.empty((len(pairs), 64), dtype=bool)
    for i, (a, b) in enumerate(zip(branch0, branch1, strict=True)):
        lo, hi = metric[prev] + a, metric[prev + 1] + b
        route[i] = hi > lo
        metric = np.maximum(lo, hi)
    at = int(metric.argmax())
    bits = np.empty(len(pairs), dtype="u1")
    for i in range(len(bits) - 1, -1, -1):
        bits[i] = bit[at]
        at = int(prev[at] + route[i, at])
    return np.packbits(bits, bitorder="little")


@cache
def _whitening():
    # One bit of the public frame whitening sequence covers four octets.
    state = 0x80
    mask = []
    for _ in range(160):
        mask.append(255 if state & 1 else 0)
        state = (state >> 1) | (((state & 0x1D).bit_count() & 1) << 7)
    return np.repeat(np.array(mask, dtype="u1"), 4)


def _checked(packet):
    if packet[-2:] == b"\0\0":
        return False
    total = acc = 0
    for byte in packet:
        total += byte
        acc += total
    return (total | acc) & 255 == 0


def _services_short(value: int) -> list[str]:
    return [name for bit, name in enumerate(_SHORT_SERVICES) if value & (0x80 >> bit)]


def _services_full(value: int) -> list[str]:
    return [name for bit, name in enumerate(_FULL_SERVICES) if value & (0x8000 >> bit)]


def _roman(number: int) -> str:
    if number <= 0 or number >= 40:
        return str(number)
    tens = ("", "X", "XX", "XXX")
    ones = ("", "I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX")
    return tens[number // 10] + ones[number % 10]


def _signed(magnitude: int, negative: bool) -> int:
    return -magnitude if negative else magnitude


def _ia5(data: bytes) -> str:
    out = []
    for byte in data:
        char = byte & 0x7F
        if char == 0x03:  # ETX
            break
        if char in (0x09, 0x0A, 0x0D) or 0x20 <= char <= 0x7E:
            out.append(chr(char))
    return "".join(out)


_ITA2_LETTERS = {
    0x01: "E", 0x02: "\n", 0x03: "A", 0x04: " ", 0x05: "S", 0x06: "I", 0x07: "U",
    0x08: "\r", 0x09: "D", 0x0A: "R", 0x0B: "J", 0x0C: "N", 0x0D: "F", 0x0E: "C",
    0x0F: "K", 0x10: "T", 0x11: "Z", 0x12: "L", 0x13: "W", 0x14: "H", 0x15: "Y",
    0x16: "P", 0x17: "Q", 0x18: "O", 0x19: "B", 0x1A: "G", 0x1C: "M", 0x1D: "X",
    0x1E: "V",
}  # fmt: skip
_ITA2_FIGURES = {
    0x01: "3", 0x02: "\n", 0x03: "-", 0x04: " ", 0x05: "'", 0x06: "8", 0x07: "7",
    0x08: "\r", 0x09: "?", 0x0A: "4", 0x0B: "\a", 0x0C: ",", 0x0D: "!", 0x0E: ":",
    0x0F: "(", 0x10: "5", 0x11: "+", 0x12: ")", 0x13: "2", 0x14: "$", 0x15: "6",
    0x16: "0", 0x17: "1", 0x18: "9", 0x19: "?", 0x1A: "&", 0x1C: ".", 0x1D: "/",
    0x1E: ";",
}  # fmt: skip


def _ita2(data: bytes) -> str:
    figures = False
    out = []
    for byte in data:
        code = byte & 0x1F
        if code == 0x1B:
            figures = True
        elif code == 0x1F:
            figures = False
        elif code == 0x00:
            continue
        elif code in (table := (_ITA2_FIGURES if figures else _ITA2_LETTERS)):
            out.append(table[code])
    return "".join(out)


_BINARY_CONTROLS = frozenset(
    {
        0x01,
        0x05,
        0x06,
        0x07,
        0x08,
        0x0B,
        0x0C,
        0x0E,
        0x0F,
        0x10,
        0x11,
        0x12,
        0x13,
        0x14,
        0x15,
        0x16,
        0x17,
        0x18,
        0x19,
        0x1A,
        0x1C,
        0x1D,
        0x1E,
        0x1F,
    }
)


def _binary_payload(payload: bytes) -> bool:
    return any((byte & 0x7F) in _BINARY_CONTROLS for byte in payload)


def _decode_text(presentation: int, payload: bytes) -> tuple[str | None, dict]:
    if presentation == 0:
        return _ia5(payload), {}
    if presentation == 6:
        return _ita2(payload), {"text_encoding": "ita2"}
    if presentation == 7:
        return None, {"payload_hex": payload.hex(), "binary": True}
    printable = sum(1 for byte in payload if 0x20 <= (byte & 0x7F) <= 0x7E or byte in (0x0A, 0x0D))
    if payload and printable * 100 >= len(payload) * 85:
        return _ia5(payload), {}
    return None, {"payload_hex": payload.hex(), "binary": True}


def _parse_stations(records: bytes, count: int) -> list[dict]:
    stations = []
    for index in range(min(count, len(records) // 6)):
        record = records[index * 6 : index * 6 + 6]
        sat_les_byte = record[0]
        satellite = (sat_les_byte >> 6) & 3
        les_id = sat_les_byte & 0x3F
        services = int.from_bytes(record[2:4], "big")
        stations.append(
            {
                "satellite": satellite,
                "les_id": les_id,
                "les": satellite * 100 + les_id,
                "services_start": record[1],
                "services": _services_full(services),
                "downlink_mhz": round(
                    (int.from_bytes(record[4:6], "big") - 8000) * 0.0025 + 1530.5, 4
                ),
            }
        )
    return stations


def _egc_area(service: int, address: bytes) -> tuple[dict, str, dict]:
    payload = address[1:] if len(address) > 1 else b""
    shape = "system"
    if service in (0x04, 0x34):
        shape = "rectangular"
    elif service in (0x14, 0x24, 0x44):
        shape = "circular"
    elif service == 0x31:
        shape = "navarea-metarea"
    elif service in (0x13, 0x73):
        shape = "coastal"
    elif service == 0x00:
        shape = "all-ships"
    elif service in (0x02, 0x72):
        shape = "fleetnet-group"
    area = {
        "shape": shape,
        "c2": service,
        "address_payload_hex": payload.hex(),
    }
    position: dict = {}
    geometry: dict | None = None
    if shape == "rectangular" and len(payload) >= 4:
        lat_byte, lon_byte, north_byte, east_byte = payload[:4]
        sw_lat = _signed(lat_byte & 0x7F, bool(lat_byte & 0x80))
        sw_lon = _signed(lon_byte, bool(north_byte & 0x80))
        north = north_byte & 0x7F
        east = east_byte
        area["c3_format"] = "D1D2La D3D4D5Lo D6D7 D8D9D10"
        geometry = {
            "sw_corner": {"lat_deg": sw_lat, "lon_deg": sw_lon},
            "north_extent_deg": north,
            "east_extent_deg": east,
            "lat_hemisphere": "S" if lat_byte & 0x80 else "N",
            "lon_hemisphere": "W" if north_byte & 0x80 else "E",
        }
        center_lon = sw_lon + east / 2
        if center_lon > 180:
            center_lon -= 360
        position = {"latitude": sw_lat + north / 2, "longitude": center_lon}
    elif shape == "circular" and len(payload) >= 4:
        lat_byte, lon_byte, radius_high, radius_low = payload[:4]
        lat = _signed(lat_byte & 0x7F, bool(lat_byte & 0x80))
        lon = _signed(lon_byte, bool(radius_high & 0x80))
        area["c3_format"] = "D1D2La D3D4D5Lo R1R2R3"
        geometry = {
            "center": {"lat_deg": lat, "lon_deg": lon},
            "radius_nm": ((radius_high & 0x7F) << 8) | radius_low,
            "lat_hemisphere": "S" if lat_byte & 0x80 else "N",
            "lon_hemisphere": "W" if radius_high & 0x80 else "E",
        }
        position = {"latitude": lat, "longitude": lon}
    elif shape in ("navarea-metarea", "coastal") and payload:
        number = payload[0]
        area["c3_format"] = "X1X2" if shape == "navarea-metarea" else "X1X2 B1 B2"
        geometry = {
            "area_number": number,
            "area_roman": _roman(number),
            "coordinator": _NAV_COORDINATORS.get(number),
        }
        if shape == "coastal":
            if len(payload) > 1 and 0x41 <= (payload[1] & 0x7F) <= 0x5A:
                geometry["coastal_area"] = chr(payload[1] & 0x7F)
            if len(payload) > 2 and (indicator := chr(payload[2] & 0x7F)) in _COASTAL_SUBJECTS:
                geometry["subject_indicator"] = indicator
                geometry["subject"] = _COASTAL_SUBJECTS[indicator]
    elif shape == "all-ships":
        area["c3_format"] = "00"
    if geometry is not None:
        area["geometry"] = geometry
    return area, shape, position


class StdcParser:
    """Parse one checked 640-byte STD-C frame at a time, retaining EGC assemblies."""

    def __init__(self, certainty: str = "measured"):
        self.certainty = certainty
        self.egc: dict[tuple[int, int, int, int, bytes], dict[str, Any]] = {}
        self.messages: dict[tuple[int, int, int], dict[str, Any]] = {}
        self.announcements: dict[tuple[int, int, int], dict[str, Any]] = {}
        self._completed: dict[tuple[int, int, int], tuple[dict[str, Any], dict[int, bytes]]] = {}
        self.satellite: int | None = None
        self.les_id: int | None = None
        self.anchored = False
        self._timings: dict[int, tuple[float, float]] = {}

    def _remember_timing(self, row: dict, onset: float | None, last: float | None) -> dict:
        if onset is not None and last is not None:
            self._timings[id(row)] = (onset, last)
        return row

    def timing(self, row: dict) -> tuple[float, float] | None:
        """Return the first and last frame delays of an assembled row, if timed."""
        return self._timings.pop(id(row), None)

    def _base(self, packet: bytes, header_size: int, variant: str) -> dict:
        row = {
            "type": "inmarsat-c",
            "variant": variant,
            "descriptor": f"0x{packet[0]:02X}",
            "header_size": header_size,
            "frame_hex": packet.hex(),
            "certainty": self.certainty,
        }
        if self.satellite is not None:
            row["satellite"] = self.satellite
        if self.les_id is not None:
            row["les_id"] = self.les_id
            row["station"] = self.les_id
        return row

    def _egc_row(
        self,
        assembly: dict[str, Any],
        *,
        header_size: int,
        packet_number: int,
        continuation: bool,
        incomplete: bool = False,
        incomplete_reason: str | None = None,
    ) -> dict:
        service = assembly["service"]
        message_sequence = assembly["message_sequence"]
        payload = b"".join(assembly["parts"][key_] for key_ in sorted(assembly["parts"]))
        raw = [assembly["raw"][key_][1] for key_ in sorted(assembly["raw"])]
        first_descriptor = assembly["raw"][min(assembly["raw"])][0]
        service_name, variant = _EGC_SERVICES.get(service, ("Unknown", "egc"))
        row = {
            "type": "inmarsat-c",
            "variant": variant,
            "descriptor": f"0x{first_descriptor:02X}",
            "header_size": header_size,
            "service": service,
            "service_name": service_name,
            "priority": assembly["priority"],
            "repetition": assembly["repetition"],
            "sequence": message_sequence,
            "message_sequence_number": message_sequence,
            "packet_number": packet_number,
            "packet_numbers": sorted({key_ // 2 for key_ in assembly["parts"]}),
            "continuation": continuation,
            "presentation": assembly["presentation"],
            "address_hex": assembly["address"].hex(),
            "frame_hex": b"".join(raw).hex(),
            "certainty": self.certainty,
        }
        if incomplete:
            row.update(
                incomplete=True,
                payload_state="incomplete",
                payload_reason=incomplete_reason
                or (
                    "missing continuation"
                    if assembly["last_continuation"]
                    else "missing EGC fragment"
                ),
            )
        area, shape, position = _egc_area(service, assembly["address"])
        row["shape"] = shape
        row["area"] = area
        row.update(position)
        text, extra = _decode_text(assembly["presentation"], payload)
        if text is not None:
            row["text"] = text
        row.update(extra)
        if self.satellite is not None:
            row["satellite"] = self.satellite
        if self.les_id is not None:
            row["les_id"] = self.les_id
            row["station"] = self.les_id
        self._remember_timing(row, assembly.get("delay"), assembly.get("last_delay"))
        return row

    def _egc(
        self, packet: bytes, header_size: int, kind: int, delay: float | None = None
    ) -> dict | None:
        offset = header_size
        if len(packet) < offset + 6 + 2:
            return None
        service = packet[offset]
        flags = packet[offset + 1]
        continuation = bool(flags & 0x80)
        priority = (flags >> 5) & 3
        repetition = flags & 0x1F
        message_sequence = int.from_bytes(packet[offset + 2 : offset + 4], "big")
        packet_number = packet[offset + 4]
        presentation = packet[offset + 5]
        address_length = _EGC_ADDRESS.get(service, 3)
        address_start = offset + 6
        if address_start + address_length > len(packet) - 2:
            return None
        address = packet[address_start : address_start + address_length]
        payload = packet[address_start + address_length : len(packet) - 2]
        part = 2 if kind == 0x32 else 1 if kind == 0x31 else 0
        key = (self.satellite or 0, self.les_id or 0, service, message_sequence, address)
        assembly: dict[str, Any] | None = self.egc.get(key)
        if assembly is None:
            assembly = {
                "service": service,
                "message_sequence": message_sequence,
                "priority": priority,
                "repetition": repetition,
                "presentation": presentation,
                "address": address,
                "parts": {},
                "raw": {},
                "double": False,
                "delay": delay,
                "last_delay": delay,
                "last_header_size": header_size,
                "last_packet_number": packet_number,
                "last_continuation": continuation,
            }
            self.egc[key] = assembly
        part_key = packet_number * 2 + (1 if part == 2 else 0)
        assembly["parts"][part_key] = payload
        assembly["raw"][part_key] = (packet[0], packet)
        assembly["double"] = assembly["double"] or part != 0
        assembly["priority"] = priority
        assembly["repetition"] = repetition
        assembly["presentation"] = presentation
        assembly["address"] = address
        assembly["last_header_size"] = header_size
        assembly["last_packet_number"] = packet_number
        assembly["last_continuation"] = continuation
        if assembly["delay"] is None and delay is not None:
            assembly["delay"] = delay
        if delay is not None:
            assembly["last_delay"] = delay
        if continuation or part == 1:
            return None
        reason = self._egc_coverage(assembly, packet_number)
        del self.egc[key]
        return self._egc_row(
            assembly,
            header_size=header_size,
            packet_number=packet_number,
            continuation=continuation,
            incomplete=reason is not None,
            incomplete_reason=reason,
        )

    @staticmethod
    def _egc_coverage(assembly: dict[str, Any], packet_number: int) -> str | None:
        """Return why an assembly lacks fragments, or None when coverage is complete."""
        numbers = sorted({key // 2 for key in assembly["parts"]})
        if numbers != list(range(numbers[0], numbers[-1] + 1)):
            return "missing EGC packet"
        if packet_number != numbers[-1]:
            return "missing EGC packet"
        if assembly["double"]:
            for number in numbers:
                if number * 2 not in assembly["parts"] or number * 2 + 1 not in assembly["parts"]:
                    return "missing EGC fragment"
        return None

    def flush_timed(self) -> list[tuple[float, dict]]:
        """Drain checked EGC fragments that never completed, retaining their evidence."""
        pending: list[tuple[float, dict]] = []
        for key in sorted(self.egc):
            assembly = self.egc[key]
            reason = self._egc_coverage(assembly, assembly["last_packet_number"]) or (
                "missing continuation" if assembly["last_continuation"] else "missing EGC fragment"
            )
            pending.append(
                (
                    assembly["delay"] or 0.0,
                    self._egc_row(
                        assembly,
                        header_size=assembly["last_header_size"],
                        packet_number=assembly["last_packet_number"],
                        continuation=assembly["last_continuation"],
                        incomplete=True,
                        incomplete_reason=reason,
                    ),
                )
            )
        self.egc.clear()
        pending.extend(self.flush_messages())
        return pending

    def flush(self) -> list[dict]:
        return [row for _, row in self.flush_timed()]

    def _bulletin(self, packet: bytes, header_size: int) -> dict | None:
        body = packet[header_size:-2]
        if len(body) < 11:
            return None
        network_version = body[0]
        frame = int.from_bytes(body[1:3], "big")
        if frame >= 10000:
            return None
        signalling_channels = body[3] >> 2
        frame_2_count = (body[4] >> 4 & 0x0F) * 2
        empty_frame = bool(body[4] >> 3 & 1)
        channel_type = body[5] >> 5
        local_id = body[5] >> 2 & 7
        sat_les = body[6]
        satellite = sat_les >> 6
        station = sat_les & 0x3F
        status_b = body[7]
        services = int.from_bytes(body[8:10], "big")
        self.satellite, self.les_id = satellite, station
        self.anchored = True
        row = self._base(packet, header_size, "bulletin")
        row.update(
            {
                "network_version": network_version,
                "frame": frame,
                "frame_number": frame,
                "signalling_channels": signalling_channels,
                "frame_2_count": frame_2_count,
                "empty_frame": empty_frame,
                "channel_type": channel_type,
                "channel_type_name": _CHANNEL_TYPES.get(channel_type, "Reserved"),
                "local_id": local_id,
                "satellite": satellite,
                "station": station,
                "les_id": station,
                "status_b": status_b,
                "status": {
                    "bauds_600": bool(status_b & 0x80),
                    "operational": bool(status_b & 0x40),
                    "in_service": bool(status_b & 0x20),
                    "clear": bool(status_b & 0x10),
                    "links_open": bool(status_b & 0x08),
                },
                "services": services,
                "service_names": _services_full(services),
                "randomizing_interval": body[10],
            }
        )
        return row

    def _signalling(self, packet: bytes, header_size: int) -> dict | None:
        body = packet[header_size:-2]
        if len(body) < 10:
            return None
        services = body[0]
        uplink = (int.from_bytes(body[1:3], "big") - 6000) * 0.0025 + 1626.5
        slots = []
        for byte in body[3:10]:
            slots.extend(((byte >> 6) & 3, (byte >> 4) & 3, (byte >> 2) & 3, byte & 3))
        row = self._base(packet, header_size, "signalling-channel")
        row.update(
            {
                "services": services,
                "service_names": _services_short(services),
                "uplink_mhz": round(uplink, 4),
                "tdm_slots": slots,
            }
        )
        return row

    @staticmethod
    def _same_announcement(first: dict[str, Any], second: dict[str, Any]) -> bool:
        fields = (
            "mes_id",
            "satellite",
            "les_id",
            "logical_channel",
            "message_reference_number",
            "sub_address",
        )
        return all(first.get(field) == second.get(field) for field in fields)

    def _announcement(self, packet: bytes, header_size: int) -> dict | list[dict] | None:
        body = packet[header_size:-2]
        if len(body) < 15:
            return None
        sat_les = body[3]
        downlink = (int.from_bytes(body[4:6], "big") - 8000) * 0.0025 + 1530.5
        service_byte = body[6]
        row = self._base(packet, header_size, "announcement")
        row.update(
            {
                "mes_id": int.from_bytes(body[0:3], "big"),
                "mes_id_hex": body[0:3].hex().upper(),
                "satellite": sat_les >> 6,
                "les_id": sat_les & 0x3F,
                "station": sat_les & 0x3F,
                "downlink_mhz": round(downlink, 4),
                "service": service_byte >> 4,
                "direction": (service_byte >> 2) & 3,
                "priority": service_byte & 3,
                "logical_channel": body[7],
                "message_reference_number": int.from_bytes(body[8:11], "big"),
                "sub_address": body[11],
                "presentation": body[12],
                "number_of_packets": body[13],
                "last_count": body[14],
            }
        )
        key = (row["satellite"], row["les_id"], row["logical_channel"])
        pending = self.messages.get(key)
        flushed: dict | None = None
        keep_announcement = True
        if pending is not None:
            held = pending.get("announcement")
            if held is None:
                pending["announcement"] = dict(row)
                pending["presentation"] = row.get("presentation")
                flushed = self._retire_if_complete(key, pending, pending["announcement"])
                if flushed is not None:
                    keep_announcement = False
            elif not self._same_announcement(held, row):
                del self.messages[key]
                flushed = self._message_row(key, pending, held, "announcement changed")
        else:
            completed = self._completed.get(key)
            if completed is not None and self._same_announcement(completed[0], row):
                keep_announcement = False
        if keep_announcement:
            self._completed.pop(key, None)
            self.announcements[key] = dict(row)
        if flushed is not None:
            return [flushed, row]
        return row

    def _login_ack(self, packet: bytes, header_size: int) -> dict | None:
        body = packet[header_size:-2]
        if len(body) < 7:
            return None
        downlink = (int.from_bytes(body[3:5], "big") - 8000) * 0.0025 + 1530.5
        row = self._base(packet, header_size, "login-ack")
        row.update(
            {
                "mes_id": int.from_bytes(body[0:3], "big"),
                "mes_id_hex": body[0:3].hex().upper(),
                "les": body[0:3].hex().upper(),
                "downlink_mhz": round(downlink, 4),
                "station_start": body[5],
            }
        )
        if len(body) >= 7:
            count = body[6]
            row["station_count"] = count
            row["stations"] = _parse_stations(body[7:], count)
        return row

    def _individual_poll(self, packet: bytes, header_size: int) -> dict | None:
        body = packet[header_size:-2]
        if len(body) < 4:
            return None
        sat_les = body[3]
        row = self._base(packet, header_size, "individual-poll")
        row.update(
            {
                "mes_id": int.from_bytes(body[0:3], "big"),
                "mes_id_hex": body[0:3].hex().upper(),
                "satellite": sat_les >> 6,
                "les_id": sat_les & 0x3F,
            }
        )
        if len(packet) >= 38:
            row["text"] = _ia5(packet[13:-2])
        return row

    def _message_row(
        self,
        key: tuple[int, int, int],
        state: dict[str, Any],
        announcement: dict[str, Any] | None,
        reason: str | None,
    ) -> dict:
        satellite, les_id, logical_channel = key
        numbers = sorted(state["parts"])
        payload = b"".join(state["parts"][number] for number in numbers)
        first_packet = state["raw"][numbers[0]]
        header_size = 2 if first_packet[0] & 0x40 == 0 else 3
        row = self._base(first_packet, header_size, "message")
        self._remember_timing(row, state.get("delay"), state.get("last_delay"))
        row.update(
            {
                "satellite": satellite,
                "les_id": les_id,
                "station": les_id,
                "logical_channel": logical_channel,
                "packet_numbers": numbers,
                "packet_number": numbers[-1],
                "packet_sequence_number": numbers[-1],
                "sequence": numbers[-1],
                "frame_hex": b"".join(state["raw"][number] for number in numbers).hex(),
            }
        )
        presentation = state.get("presentation")
        if presentation is None and announcement is not None:
            presentation = announcement.get("presentation")
        if presentation is None:
            presentation = 7 if _binary_payload(payload) else 0
        row["presentation"] = presentation
        if announcement is not None:
            for field in (
                "mes_id",
                "mes_id_hex",
                "message_reference_number",
                "sub_address",
                "service",
                "direction",
                "priority",
                "downlink_mhz",
                "number_of_packets",
                "last_count",
            ):
                if field in announcement:
                    row[field] = announcement[field]
            row["announcement"] = {
                field: announcement[field]
                for field in (
                    "mes_id",
                    "mes_id_hex",
                    "message_reference_number",
                    "sub_address",
                    "presentation",
                    "number_of_packets",
                    "last_count",
                    "service",
                    "direction",
                    "priority",
                    "downlink_mhz",
                )
                if field in announcement
            }
            mes_hex = announcement.get("mes_id_hex")
            if mes_hex:
                row["parties"] = [
                    {"role": "receiver", "scheme": "inmarsat-mes", "value": mes_hex},
                    {"role": "sender", "scheme": "inmarsat-les", "value": f"{satellite}:{les_id}"},
                ]
        text, extra = _decode_text(presentation, payload)
        if text is not None:
            row["text"] = text
        row.update(extra)
        if reason is not None:
            row.update(incomplete=True, payload_state="incomplete", payload_reason=reason)
        return row

    def _message(
        self,
        packet: bytes,
        header_size: int,
        delay: float | None = None,
    ) -> dict | list[dict] | None:
        body = packet[header_size:-2]
        if len(body) < 3:
            return None
        sat_les = body[0]
        satellite, les_id = sat_les >> 6, sat_les & 0x3F
        logical_channel = body[1]
        sequence = body[2]
        payload = body[3:]
        key = (satellite, les_id, logical_channel)
        announcement = self.announcements.get(key)
        state: dict[str, Any] | None = self.messages.get(key)
        if state is None:
            completed = self._completed.get(key)
            if completed is not None:
                if completed[1].get(sequence) == packet:
                    return None
                self._completed.pop(key, None)
        if state is not None:
            numbers = state["parts"]
            if sequence in numbers and state["raw"].get(sequence) == packet:
                return None
            expected = announcement.get("number_of_packets") if announcement else None
            new_message = sequence in numbers
            if expected:
                new_message = new_message or sequence >= expected
            elif sequence == 0 and numbers and 0 not in numbers:
                new_message = True
            if new_message:
                previous = state
                del self.messages[key]
                self.announcements.pop(key, None)
                announcement = None
                out = self._message_row(
                    key, previous, previous.get("announcement"), "new message on logical channel"
                )
                state = None
            else:
                out = None
        else:
            out = None
        if state is None:
            fresh: dict[str, Any] = {
                "parts": {},
                "raw": {},
                "delay": delay,
                "last_delay": delay,
                "presentation": announcement.get("presentation") if announcement else None,
                "announcement": announcement,
            }
            self.messages[key] = fresh
            state = fresh
        state["parts"][sequence] = payload
        state["raw"][sequence] = packet
        if state["delay"] is None and delay is not None:
            state["delay"] = delay
        if delay is not None:
            state["last_delay"] = delay
        if announcement is not None:
            state["announcement"] = announcement
            state["presentation"] = announcement.get("presentation")
        if announcement is None:
            return out
        row = self._retire_if_complete(key, state, announcement)
        if row is None:
            return out
        if out is not None:
            return [out, row]  # type: ignore[return-value]
        return row

    @staticmethod
    def _message_coverage(announcement: dict[str, Any] | None, numbers: list[int]) -> str | None:
        """Return why a message assembly is uncertain, or None when complete."""
        if not numbers or numbers[0] != 0:
            return "missing message packet"
        if announcement is None:
            return "missing announcement"
        expected = announcement.get("number_of_packets") or 1
        if numbers != list(range(expected)):
            return "missing message packet"
        return None

    def _retire_if_complete(
        self,
        key: tuple[int, int, int],
        state: dict[str, Any],
        announcement: dict[str, Any],
    ) -> dict | None:
        expected = announcement.get("number_of_packets") or 1
        numbers = sorted(state["parts"])
        if len(numbers) < expected:
            return None
        del self.messages[key]
        self.announcements.pop(key, None)
        reason = self._message_coverage(announcement, numbers)
        if reason is None:
            self._completed[key] = (dict(announcement), dict(state["raw"]))
        else:
            self._completed.pop(key, None)
        return self._message_row(key, state, announcement, reason)

    def flush_messages(self) -> list[tuple[float, dict]]:
        """Drain joined single-ship messages, retaining missing parts as incomplete."""
        pending: list[tuple[float, dict]] = []
        for key in sorted(self.messages):
            state = self.messages[key]
            numbers = sorted(state["parts"])
            announcement = state.get("announcement") or self.announcements.get(key)
            reason = self._message_coverage(announcement, numbers)
            pending.append(
                (
                    state["delay"] or 0.0,
                    self._message_row(key, state, announcement, reason),
                )
            )
        self.messages.clear()
        self.announcements.clear()
        self._completed.clear()
        return pending

    def _les_list(self, packet: bytes, header_size: int) -> dict | None:
        body = packet[header_size:-2]
        if len(body) < 2:
            return None
        count = body[1]
        row = self._base(packet, header_size, "les-list")
        row.update(
            {
                "station_start": body[0],
                "station_count": count,
                "stations": _parse_stations(body[2:], count),
            }
        )
        return row

    def _logical_clear(self, packet: bytes, header_size: int) -> dict | list[dict] | None:
        body = packet[header_size:-2]
        if len(body) < 5:
            return None
        sat_les = body[3]
        row = self._base(packet, header_size, "logical-channel-clear")
        row.update(
            {
                "mes_id": int.from_bytes(body[0:3], "big"),
                "mes_id_hex": body[0:3].hex().upper(),
                "satellite": sat_les >> 6,
                "les_id": sat_les & 0x3F,
                "logical_channel": body[4],
            }
        )
        key = (row["satellite"], row["les_id"], row["logical_channel"])
        pending = self.messages.pop(key, None)
        self.announcements.pop(key, None)
        self._completed.pop(key, None)
        if pending is not None:
            flushed = self._message_row(
                key, pending, pending.get("announcement"), "logical channel cleared"
            )
            return [flushed, row]
        return row

    def parse_frame(self, frame: bytes, delay: float | None = None) -> list[dict]:
        rows: list[dict] = []
        bulletin_row: dict | None = None
        egc_rows: list[dict] = []
        at = 0
        while at < len(frame):
            descriptor = frame[at]
            if descriptor == 0:
                break
            if descriptor & 0x80 == 0:
                header_size, length, kind = 1, (descriptor & 0x0F) + 1, (descriptor >> 4) & 7
            elif descriptor & 0x40 == 0:
                if at + 1 >= len(frame):
                    break
                header_size, length, kind = 2, frame[at + 1] + 2, descriptor & 0x3F
            else:
                if at + 2 >= len(frame):
                    break
                header_size = 3
                length = int.from_bytes(frame[at + 1 : at + 3], "big") + 3
                kind = descriptor & 0x3F
            if length < header_size + 2 or at + length > len(frame):
                break
            packet = frame[at : at + length]
            at += length
            if not _checked(packet):
                continue
            row: dict | list[dict] | None = None
            if kind in (0x30, 0x31, 0x32) and header_size in (2, 3):
                row = self._egc(packet, header_size, kind, delay)
                if row is not None:
                    egc_rows.append(row)
            elif kind == 0x07 and header_size == 1:
                row = self._bulletin(packet, header_size)
                if row is not None:
                    bulletin_row = row
            elif kind == 0x06 and header_size == 1:
                row = self._signalling(packet, header_size)
            elif kind == 0x01 and header_size >= 2:
                row = self._announcement(packet, header_size)
            elif kind == 0x12 and header_size >= 2:
                # 0x92 is normally Login Acknowledgment; some references label the
                # fixed 19-byte Announcement layout with this descriptor.
                if len(packet) == 19 and packet[1] == 17:
                    row = self._announcement(packet, header_size)
                else:
                    row = self._login_ack(packet, header_size)
            elif kind == 0x23 and header_size >= 2:
                row = self._individual_poll(packet, header_size)
            elif kind == 0x2A and header_size >= 2:
                row = self._message(packet, header_size, delay)
            elif kind == 0x2B and header_size >= 2:
                row = self._les_list(packet, header_size)
            elif kind == 0x02 and header_size == 1:
                row = self._logical_clear(packet, header_size)
            if isinstance(row, list):
                rows.extend(row)
            elif row is not None:
                rows.append(row)
        if bulletin_row is not None:
            bulletin_row["safetynet"] = [dict(row) for row in egc_rows]
        return rows


def _safetynet(frame: bytes, at: int = 0):
    """Yield checked EGC packets in a frame, walking past unrelated packets."""
    parser = StdcParser()
    source = frame
    if at and not (frame[:1] == b"\x7d" and len(frame) >= 14 and _checked(frame[:14])):
        source = frame[at:]
    rows = [*parser.parse_frame(source), *parser.flush()]
    for row in rows:
        if row.get("service") is not None and row.get("variant") in (
            "SafetyNET",
            "FleetNET",
            "system",
            "egc",
        ):
            yield row


def _public(
    frame: bytes, parser: StdcParser | None = None, delay: float | None = None
) -> list[dict] | None:
    # Anchor a frame to a checked bulletin board before looking at later data. Once
    # anchored, a later frame may carry only the continuation of an EGC message.
    if len(frame) < 14:
        return None
    parser = parser or StdcParser()
    if frame[0] == 0x7D and _checked(frame[:14]):
        if int.from_bytes(frame[2:4], "big") >= 10000:
            return None
        rows = parser.parse_frame(frame, delay)
        return rows or None
    if parser.anchored:
        rows = parser.parse_frame(frame, delay)
        return rows or None
    return None


def _frame(soft):
    matrix = soft.reshape(_ROWS, _COLUMNS)
    evidence = matrix[:, :2].sum(axis=1) * _MARKER
    sign = np.where(np.convolve(evidence, np.ones(7), "same") >= 0, 1, -1)
    data = (matrix[:, 2:] * sign[:, None])[_ROW_ORDER].T.ravel()
    octets = _viterbi(-data) ^ _whitening()
    # The framing checks distinguish the two BPSK data polarities.
    if octets[0] == (0x7D ^ 255):
        octets ^= 255
    return octets.tobytes()


def _certainty(context, seconds: float) -> str:
    duration = max(0.0, context.seconds if context is not None else seconds)
    trials = max(4.0, ceil(duration / 24.0) * 10.0)
    bits = 8.0 + 16.0 - math.log2(10_000 / 65_536)
    return "decoded" if math.log2(trials) - bits < math.log2(1e-6) else "measured"


def read(iq, rate, context=None):
    """Yield timed, checksum-verified STD-C packets from complete frames."""
    if not 4800 <= rate <= 96000 or iq.ndim != 1:
        return
    step = _STEP_S * rate
    margin = _MARGIN_S * rate
    frame_samples = ceil(_FRAME_S * rate)
    parser = StdcParser(_certainty(context, len(iq) / rate))
    window = len(iq) / rate

    def timed(row, delay):
        timing = parser.timing(row)
        if timing is None:
            span = _FRAME_S
        else:
            delay, last = timing
            span = max(_FRAME_S, last - delay + _FRAME_S)
        duration = min(span, max(0.0, window - delay))
        return (
            delay,
            "Fletcher-16",
            dict(
                row,
                timing="window",
                time_window_s=duration,
                duration_s=duration,
            ),
        )

    for begin in range(0, len(iq) - frame_samples + 1, step):
        start = max(0, begin - margin)
        end = min(len(iq), begin + step + frame_samples + margin)
        acquired = _soft(iq[start:end], rate)
        if acquired is None:
            continue
        stamps, soft = acquired
        limit = 2 * ceil((end - start) / rate / _FRAME_S)
        for index in sorted(_starts(soft, limit)):
            delay = start / rate + stamps[index]
            if not begin / rate <= delay < (begin + step) / rate:
                continue
            rows = _public(_frame(soft[index : index + _SYMBOLS]), parser, delay)
            if not rows:
                continue
            for row in rows:
                yield timed(row, delay)
    for delay, row in parser.flush_timed():
        yield timed(row, delay)
