"""myenergi mains link, from the supplied binary FSK frame specification.

The type words follow disneysw/myenergi-Interceptor (PacketHeader).
PeterTM/mqtt-energi documents the corresponding Eddi frequency and
voltage offsets relative to its Ethernet message length field.

No published standard assumed. The 32 MHz clock divided by 417 gives the
symbol rate. A higher tone is one. The length excludes itself and the CRC.
"""

from __future__ import annotations

import binascii
import math
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from fractions import Fraction
from typing import Literal

import numpy as np
from numpy.typing import NDArray
from scipy.ndimage import uniform_filter1d
from scipy.signal import firwin, resample_poly

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.model import Candidate, Certainty, Evidence, Fact, FactValue

_CLOCK = Fraction(32_000_000, 417)
BAUD = float(_CLOCK)
_PHASES = 8
# Keep both FSK tones and their first modulation sidebands.
_FILTER = firwin(129, 1.2 * BAUD, fs=_PHASES * BAUD).astype(np.float32)
_MAX_REPORTS = 16
# Much shorter than the shortest complete frame (320 symbols, about 4 ms).
SAME_ONSET_S = 0.001
_OFFSETS = (0, -1000, 1000, -2000, 2000)
_PREFIX = np.unpackbits(np.frombuffer(bytes.fromhex("aaaaaa69817e96"), dtype=np.uint8)).tobytes()
_TYPES = {
    30: "short",
    34: "medium",
    38: "length-38",
    56: "length-56",
    61: "long",
    **{
        length: f"length-{length}" for length in range(30, 62) if length not in {30, 34, 38, 56, 61}
    },
}
_LENGTHS = range(30, 62)
_VOLTAGE = Fact("V", 90, 265)
_FREQUENCY = Fact("Hz", 45, 65)
_DEVICE_CLASSES = {1: "eddi", 2: "zappi", 3: "libbi", 4: "harvi"}


def _budget(context: Context) -> tuple[Certainty, int]:
    # Under independent fair noise bits, each alignment needs 24 preamble,
    # 32 sync and 16 check bits, plus one of the supported lengths in eight bits.
    # Union bound, not assuming independent trials. Charge the entire recording
    # at every integer Hz of tuning, all phases and double for window overlap.
    trials = 2 * context.rate_hz * _PHASES * len(_OFFSETS) * math.ceil(context.seconds * BAUD)
    # Charge each demodulation separately. One attempt still searches every
    # supported length, so its bound must include all of them before claiming
    # decoded sweep evidence.
    for attempts in (3, 2, 1):
        if 0 < trials * len(_LENGTHS) * attempts * 1_000_000 < 2**80:
            return Certainty.DECODED, attempts
    return Certainty.MEASURED, 1


def unmask(frame: bytes) -> bytes:
    """Undo the myenergi counting XOR mask; the length octet is not masked."""
    if not frame:
        return b""
    return bytes([frame[0]]) + bytes(
        byte ^ (0x7F - index) for index, byte in enumerate(frame) if index
    )


def _u16(data: bytes, at: int) -> int:
    return int.from_bytes(data[at : at + 2], "little")


def _i16(data: bytes, at: int) -> int:
    return int.from_bytes(data[at : at + 2], "little", signed=True)


def _u32(data: bytes, at: int) -> int:
    return int.from_bytes(data[at : at + 4], "little")


def _i32(data: bytes, at: int) -> int:
    return int.from_bytes(data[at : at + 4], "little", signed=True)


def _serial(data: bytes, at: int) -> int | None:
    if len(data) < at + 4:
        return None
    value = _u32(data, at)
    return value if value not in (0, 0xFFFFFFFF) else None


def decode(frame: bytes) -> dict | None:
    """Unmask and decode the documented myenergi RF record fields."""
    length = frame[0] if frame else 0
    if length not in _LENGTHS or len(frame) != length + 1:
        return None
    u = unmask(frame)
    packet_type = _u16(u, 2)
    result: dict[str, object] = {
        "frame_type": _TYPES[length],
        "frame_length": length,
        "frame_hex": frame.hex(),
        "layout": "wire length and payload; preamble, sync and CRC removed",
    }
    measurements: list[dict[str, object]] = []
    seen: set[str] = set()
    parties: list[dict[str, str]] = []

    def measurement(name: str, value: float, unit: str, low: float, high: float) -> None:
        if name in seen or not math.isfinite(value) or not low <= value <= high:
            return
        seen.add(name)
        measurements.append({"name": name, "value": value, "unit": unit})

    def party(serial: int | None) -> None:
        if serial is None:
            return
        value = str(serial)
        if not any(entry["value"] == value for entry in parties):
            parties.append({"role": "device", "scheme": "mains-energy", "value": value})

    def serial_fields(at: int) -> None:
        party(_serial(u, at))

    def frequency(at: int = 10) -> None:
        value = _u16(u, at) / 100
        if _FREQUENCY.allows(value):
            result["frequency_hz"] = value
            measurement("frequency", value, "Hz", 45, 65)

    # Historical short and multi-phase layouts apply only to frames without a
    # device record type, so they cannot overlap device-specific fields.
    if length == 30 and packet_type not in (0x3510, 0x3601, 0x3730):
        voltage = _u16(u, 26) / 10
        if _VOLTAGE.allows(voltage):
            result["voltage_v"] = voltage
            measurement("voltage", voltage, "V", 90, 265)
    elif length == 61 and packet_type not in (0x3510, 0x3601, 0x3730):
        for n, offset in enumerate((36, 38, 40), 1):
            voltage = _u16(u, offset) / 10
            if _VOLTAGE.allows(voltage):
                result[f"voltage_{n}_v"] = voltage
                measurement(f"voltage_{n}", voltage, "V", 90, 265)
        frequency(42)
        if packet_type == 0x5A5A:
            serial_fields(58)

    if packet_type == 0x3510:
        serial_fields(6)
        device_type = _DEVICE_CLASSES.get((u[4] >> 3) & 0x07)
        if length == 30:
            device_type = "eddi"
        if device_type:
            result["device_type"] = device_type
        if device_type == "eddi":
            # Published Eddi packet layouts by record length:
            # 30 = type 1 (0x1F), 31 = type 2 (0x20), 38 = 0x27, 42 = type 3 (0x2B).
            # Each length carries its own offsets; never apply minimum-length
            # checks that reinterpret the same word under two layouts.
            if length in (30, 31, 38, 42):
                frequency(10)
                diverted = _u16(u, 20) / 100
                measurement("diverted_energy", diverted, "kWh", 0, 1e6)
                if length == 30:
                    voltage = _u16(u, 26) / 10
                    if _VOLTAGE.allows(voltage):
                        result["voltage_v"] = voltage
                        measurement("voltage", voltage, "V", 90, 265)
                elif length == 31:
                    measurement("divert_power", _i16(u, 28), "W", -100_000, 100_000)
                    measurement("divert_current", _i16(u, 30) / 100, "A", -200, 200)
                elif length == 42:
                    measurement("grid_power", _i16(u, 28), "W", -1_000_000, 1_000_000)
                    measurement("generation_power", _i16(u, 36), "W", -1_000_000, 1_000_000)
        elif device_type == "zappi":
            if length >= 12:
                frequency(10)
            if length == 32:
                measurement("charging_power", _u16(u, 14), "W", 0, 100_000)
            elif length == 31:
                measurement("session_energy", _u16(u, 20) / 100, "kWh", 0, 10_000)
            elif length in (50, 53):
                measurement("pwm", _u16(u, 28) / 100, "%", 0, 100)
            if length >= 24:
                measurement("mode_code", u[23] & 3, "code", 0, 3)
            offset = 24
            while offset + 8 <= len(u):
                size = u[offset] & 0x0F
                if size == 0 or offset + size > len(u):
                    break
                if size == 8 and (u[offset] >> 4) == 0:
                    overlaps_pwm = length in (50, 53) and offset <= 28 < offset + size
                    if not overlaps_pwm:
                        channel = u[offset + 1] >> 4
                        if channel:
                            measurement(
                                f"ct_{channel}_power",
                                _i16(u, offset + 4),
                                "W",
                                -1_000_000,
                                1_000_000,
                            )
                            measurement(
                                f"ct_{channel}_current",
                                _i16(u, offset + 6) / 100,
                                "A",
                                -1_000,
                                1_000,
                            )
                offset += size
        elif device_type == "libbi":
            if length >= 12:
                frequency(10)
            if length >= 24 and u[12] <= 100:
                # Shared Libbi record: battery state of charge at offset 12.
                measurement("battery_soc", u[12], "%", 0, 100)
        else:
            if length >= 12:
                frequency(10)
            if length >= 22:
                diverted = _u16(u, 20) / 100
                measurement("diverted_energy", diverted, "kWh", 0, 1e6)
    elif packet_type == 0x3601:
        result["device_type"] = "zappi"
        if length >= 10:
            measurement("grid_power", _i32(u, 6), "W", -1_000_000, 1_000_000)
        if length >= 14:
            measurement("generation_power", _i32(u, 10), "W", -1_000_000, 1_000_000)
    elif packet_type == 0x3730:
        result["device_type"] = "harvi"
        if length >= 37:
            party(_serial(u, 6))
            party(_serial(u, 10))
            for channel in range(1, 4):
                offset = 18 + 8 * (channel - 1)
                measurement(f"ct_{channel}_power", _i16(u, offset), "W", -1_000_000, 1_000_000)
                measurement(f"ct_{channel}_current", _i16(u, offset + 2) / 100, "A", -1_000, 1_000)
    elif packet_type == 0x5A5A and length != 61 and length >= 44:
        for n, offset in enumerate((36, 38, 40), 1):
            voltage = _u16(u, offset) / 10
            if _VOLTAGE.allows(voltage):
                result[f"voltage_{n}_v"] = voltage
                measurement(f"voltage_{n}", voltage, "V", 90, 265)
        frequency(42)

    if measurements:
        result["measurements"] = measurements
    if parties:
        result["parties"] = parties
    return result


def _facts(frame: bytes) -> dict[str, FactValue]:
    """Sweep metadata and the legacy plausible voltage/frequency facts."""
    if not frame or frame[0] not in _LENGTHS:
        return {}
    u = unmask(frame)
    length = frame[0]
    result: dict[str, FactValue] = {"frame_type": _TYPES[length]}
    if length == 30:
        if _u16(u, 2) == 0x3510:
            frequency = _u16(u, 10) / 100
            if _FREQUENCY.allows(frequency):
                result["frequency_hz"] = frequency
        voltage = _u16(u, 26) / 10
        if _VOLTAGE.allows(voltage):
            result["voltage_v"] = voltage
    elif length == 61:
        for n, offset in enumerate((36, 38, 40), 1):
            voltage = _u16(u, offset) / 10
            if _VOLTAGE.allows(voltage):
                result[f"voltage_{n}_v"] = voltage
        frequency = _u16(u, 42) / 100
        if _FREQUENCY.allows(frequency):
            result["frequency_hz"] = frequency
    return result


def _valid(bits: NDArray, power: NDArray, extended: bool) -> bytes | None:
    # No trailing partial octet may be zero-filled by packbits.
    available = (len(bits) - len(_PREFIX)) // 8
    wire = np.packbits(bits[len(_PREFIX) : len(_PREFIX) + 8 * available]).tobytes()
    if not wire or wire[0] not in (_LENGTHS if extended else _TYPES) or available < wire[0] + 3:
        return None
    end = wire[0] + 1
    check = binascii.crc_hqx(wire[:end], 0x1D0F) ^ 0xFFFF
    if check.to_bytes(2, "big") != wire[end : end + 2]:
        return None
    # Filter tails into a silent gap must not supply missing bits.
    power = power[: len(_PREFIX) + 8 * (end + 2)]
    level = np.median(power)
    if min(power[0], power[-1]) > level / 2 and np.all(power > 0.05 * level):
        return wire[:end]
    return None


def _coherent(cells: NDArray, taps: NDArray) -> bytes | None:
    # Both tones advance by nearly half a turn per symbol. Remove
    # alternating signs and average locally to track the common phase.
    high, low = taps @ cells.T
    signs = np.ones(len(high), dtype=np.float32)
    signs[1::2] = -1
    reference = uniform_filter1d((high + low) * signs, 13) * signs
    bits = ((high - low) * reference.conj()).real > 0
    if bits[: len(_PREFIX)].tobytes() != _PREFIX:
        return None
    return _valid(bits, np.maximum(abs(high), abs(low)) ** 2, True)


def _checked(
    high: NDArray, low: NDArray, samples: NDArray, taps: NDArray | None, retry: NDArray | None
) -> Iterator[tuple[int, bytes]]:
    for phase in range(_PHASES):
        ones = high[phase::_PHASES] > low[phase::_PHASES]
        bits = ones.tobytes()
        start = bits.find(_PREFIX)
        while start >= 0:
            at = phase + _PHASES * start
            window = ones[start : start + len(_PREFIX) + 64 * 8]
            cells = slice(at, at + len(window) * _PHASES, _PHASES)
            frame = _valid(window, np.maximum(high[cells], low[cells]), taps is not None)
            if frame is None and taps is not None:
                block = samples[at : cells.stop]
                frame = _coherent(block.reshape(-1, _PHASES), taps)
                if frame is None and retry is not None:
                    # Reject out-of-band noise only around an intact prefix.
                    clean = np.convolve(block, _FILTER, "same").reshape(-1, _PHASES)
                    upper, lower = abs(retry @ clean.T) ** 2
                    bits_clean = upper > lower
                    if bits_clean[: len(_PREFIX)].tobytes() == _PREFIX:
                        frame = _valid(bits_clean, np.maximum(upper, lower), True)
            if frame is not None:
                yield at, frame
            start = bits.find(_PREFIX, start + 1)


@dataclass(frozen=True, slots=True, kw_only=True)
class MainsBurst(Evidence):
    """Timing within the channel, without attaching the private frame bytes."""

    delay: float
    duration: float


def _candidates(
    x: NDArray[np.complex64], rate: int, attempts: int
) -> Iterator[tuple[float, bytes]]:
    if rate < 200_000 or len(x) < 320 * rate / BAUD:
        return
    # Keep every sample in each projection, sliding by one sample per phase.
    # Bound the polyphase filter size even for unusual source sample rates.
    ratio = (_PHASES * _CLOCK / rate).limit_denominator(8192)
    samples = resample_poly(x, ratio.numerator, ratio.denominator)
    samples_per_second = rate * float(ratio)
    times = np.arange(_PHASES) / (_PHASES * BAUD)
    for offset in _OFFSETS:
        # Compare squared projections on the two tones over one symbol.
        tones = (offset + np.array([0.5, -0.5]) * BAUD)[:, None]
        taps = np.exp(-2j * np.pi * tones * times).astype(np.complex64)
        high, low = (abs(np.convolve(samples, tap[::-1], "valid")) ** 2 for tap in taps)
        coherent = None
        if attempts >= 2:
            tones = (offset + np.array([40000, -40000]))[:, None]
            coherent = np.exp(-2j * np.pi * tones * times).astype(np.complex64)
        for at, frame in _checked(high, low, samples, coherent, taps if attempts == 3 else None):
            yield at / samples_per_second, frame


def _frames(
    x: NDArray[np.complex64], rate: int, seen: set[bytes], attempts: int
) -> Iterator[tuple[float, bytes]]:
    # Sweep evidence still keeps one report per distinct body across pieces.
    starts: dict[bytes, float] = {}
    for at, frame in _candidates(x, rate, attempts):
        if frame not in seen:
            starts[frame] = min(at, starts.get(frame, at))
            if len(starts) + len(seen) > _MAX_REPORTS:
                del starts[max(starts, key=starts.__getitem__)]
    for frame in sorted(starts, key=starts.__getitem__):
        yield starts[frame], frame


def packet_frames(
    x: NDArray[np.complex64],
    rate: int,
    attempts: int,
    *,
    stop: float,
    previous: tuple[float, bytes] | None = None,
) -> Iterator[tuple[float, bytes]]:
    """Keep the earliest bounded set of complete RF transmissions in this window."""
    reports: list[tuple[float, bytes]] = []
    for at, frame in _candidates(x, rate, attempts):
        if at >= stop or frame[0] not in _TYPES:
            continue  # Lookahead and unknown layouts cannot spend the report allowance.
        if previous is not None and frame == previous[1] and abs(at - previous[0]) <= SAME_ONSET_S:
            continue
        # Frequency and symbol-clock retries of one burst can all pass CRC.
        for index, (old_at, old_frame) in enumerate(reports):
            if old_frame == frame and abs(at - old_at) <= SAME_ONSET_S:
                reports[index] = min(at, old_at), frame
                break
        else:
            reports.append((at, frame))
            if len(reports) > _MAX_REPORTS:
                reports.remove(max(reports))
    yield from sorted(reports)


class MainsEnergy:
    name = "mains-energy"
    version = 5
    types = ("mains-energy",)
    scope: Literal["channel"] = "channel"
    needs = ()
    facts: Mapping[str, Fact] = {
        "frame_type": Fact(words=frozenset(_TYPES.values())),
        "voltage_v": _VOLTAGE,
        "voltage_1_v": _VOLTAGE,
        "voltage_2_v": _VOLTAGE,
        "voltage_3_v": _VOLTAGE,
        "frequency_hz": _FREQUENCY,
    }

    def wants(self, candidate: Candidate) -> bool:
        return 60_000 <= candidate.width_hz <= 260_000 and candidate.on_air_s >= 0.004

    def examine(self, subject: Channel, context: Context) -> Iterator[Evidence]:
        certainty, attempts = _budget(context)
        seen: set[bytes] = set()
        for span, piece in zip(subject.times, subject.pieces, strict=True):
            for at, frame in _frames(subject.iq[piece], subject.rate_hz, seen, attempts):
                if certainty != Certainty.DECODED:
                    yield Evidence(self.types[0], certainty, 1.0)
                    return
                seen.add(frame)
                yield MainsBurst(
                    self.types[0],
                    certainty,
                    1.0,
                    _facts(frame),
                    delay=span.start - subject.times[0].start + at,
                    duration=(len(_PREFIX) + 8 * (len(frame) + 2)) / BAUD,
                )
                if len(seen) == _MAX_REPORTS:
                    return


DETECTORS = (MainsEnergy(),)
