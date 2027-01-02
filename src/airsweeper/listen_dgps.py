"""Read centred IALA marine DGPS MSK RTCM 2.x frames.

ITU-R M.823-3 Annex 1 (Figure 1, Table 1, sections 1.3, 1.5 to 1.7, 3.1 and 3.2)
and IS-GPS-200N Table 20-XIV (linked word parity). Verify every word and retain
the station identity, Type 3 position, Type 7 almanac and Type 16 safety text.
No corrections are applied and no error correction is attempted.
"""

import math
from collections.abc import Iterator
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray
from scipy.signal import resample_poly

from airsweeper.listen_noise import label

NAME = "listen_dgps"
VERSION = 3
MODES = ("dgps",)

_RATE = 1600  # An integral number of samples at each GPS rate.
_BAUDS = (50, 100, 200)
_MAX_OFFSET_HZ = 100  # The file bank can leave up to half a tuning bin.
_TYPES = frozenset({1, 3, 4, 5, 6, 7, 9, 16, 27})
_PARITY_MASKS = (0xEC7CD2, 0x763E69, 0xBB1F34, 0x5D8F9A, 0xAEC7CD, 0x2DEA27)
_ALMANAC_RATES = (25, 50, 100, 110, 150, 200, 250, 300)


@dataclass(frozen=True)
class _Frame:
    start: int
    stop: int
    station: int
    kind: int
    words: int
    z_count: int
    sequence: int
    health: int
    header: int = 0
    second: int = 0
    data: tuple[int, ...] = ()

    def follows(self, previous: _Frame) -> bool:
        return self.station == previous.station and self.sequence == (previous.sequence + 1) % 8

    def frame_hex(self) -> str:
        words = (self.header, self.second, *self.data)
        return b"".join(word.to_bytes(3, "big") for word in words).hex()

    def fields(self, baud: int, certainty: str = "measured") -> dict:
        fields = {
            "type": "dgps",
            "symbol_rate": baud,
            "message_type": self.kind,
            "data_words": self.words,
            "z_count": self.z_count,
            "sequence": self.sequence,
            "station_health": self.health,
            "station_id": self.station,
            "parties": [{"scheme": "dgps", "role": "sender", "value": str(self.station)}],
            "frame_hex": self.frame_hex(),
            "certainty": certainty,
        }
        payload = b"".join(word.to_bytes(3, "big") for word in self.data)
        reader = _Reader(payload)
        if self.kind == 3 and reader.left() >= 96:
            x_m = reader.signed(32) * 0.01
            y_m = reader.signed(32) * 0.01
            z_m = reader.signed(32) * 0.01
            fields.update(x_m=round(x_m, 3), y_m=round(y_m, 3), z_m=round(z_m, 3))
            position = _ecef_to_wgs84(x_m, y_m, z_m)
            if position is not None:
                lat, lon, height_m = position
                fields.update(
                    latitude=round(lat, 6),
                    longitude=round(lon, 6),
                    altitude_m=round(height_m, 2),
                )
        elif self.kind == 7:
            almanac = []
            while reader.left() >= 72:
                lat = reader.signed(16) * 0.002747
                lon = reader.signed(16) * 0.005493
                range_km = reader.unsigned(10)
                frequency_khz = reader.unsigned(12) * 0.1 + 190.0
                health = reader.unsigned(2)
                station_id = reader.unsigned(10)
                bitrate = _ALMANAC_RATES[reader.unsigned(3)]
                fsk = bool(reader.unsigned(1))
                reader.unsigned(2)
                almanac.append(
                    {
                        "latitude": round(lat, 4),
                        "longitude": round(lon, 4),
                        "range_km": range_km,
                        "frequency_khz": round(frequency_khz, 1),
                        "health": health,
                        "station_id": station_id,
                        "bitrate": bitrate,
                        "fsk": fsk,
                    }
                )
            fields["almanac"] = almanac
        elif self.kind == 16:
            chars = []
            while reader.left() >= 8:
                byte = reader.unsigned(8)
                if byte == 0:
                    break
                chars.append(chr(byte) if 0x20 <= byte < 0x7F else "?")
            fields["text"] = "".join(chars).rstrip()
        return fields


class _Reader:
    def __init__(self, data: bytes):
        self.value = int.from_bytes(data, "big")
        self.total = len(data) * 8
        self.pos = 0

    def left(self) -> int:
        return self.total - self.pos

    def unsigned(self, bits: int) -> int:
        if self.pos + bits > self.total:
            raise ValueError("short RTCM payload")
        shift = self.total - self.pos - bits
        value = (self.value >> shift) & ((1 << bits) - 1)
        self.pos += bits
        return value

    def signed(self, bits: int) -> int:
        value = self.unsigned(bits)
        return value - (1 << bits) if value & (1 << (bits - 1)) else value


def _ecef_to_wgs84(x_m: float, y_m: float, z_m: float) -> tuple[float, float, float] | None:
    if not all(math.isfinite(value) for value in (x_m, y_m, z_m)) or (x_m == y_m == z_m == 0):
        return None
    a = 6378137.0
    f = 1 / 298.257223563
    e2 = f * (2 - f)
    b = a * (1 - f)
    p = math.hypot(x_m, y_m)
    lon = math.degrees(math.atan2(y_m, x_m)) if p else 0.0
    if p < 1e-9:
        lat = math.copysign(90.0, z_m) if z_m else 0.0
        height = abs(z_m) - b
        return lat, lon, height
    lat = math.atan2(z_m, p * (1 - e2))
    for _ in range(12):
        sin_lat = math.sin(lat)
        radius = a / math.sqrt(1 - e2 * sin_lat * sin_lat)
        cos_lat = math.cos(lat)
        height = p / cos_lat - radius if abs(cos_lat) > 1e-12 else abs(z_m) - radius * (1 - e2)
        updated = math.atan2(z_m, p * (1 - e2 * radius / (radius + height)))
        if abs(updated - lat) < 1e-13:
            lat = updated
            break
        lat = updated
    sin_lat = math.sin(lat)
    radius = a / math.sqrt(1 - e2 * sin_lat * sin_lat)
    cos_lat = math.cos(lat)
    height = p / cos_lat - radius if abs(cos_lat) > 1e-12 else abs(z_m) - radius * (1 - e2)
    lat_deg, lon_deg = math.degrees(lat), lon
    if not (-90 <= lat_deg <= 90 and math.isfinite(height)):
        return None
    if lon_deg > 180:
        lon_deg -= 360
    elif lon_deg < -180:
        lon_deg += 360
    return lat_deg, lon_deg, height


def _word(bits, good, start: int) -> int | None:
    """Recover the 24 data bits using D30*, then check all six parity bits."""
    if start + 30 > len(bits) or not good[start - 2 : start + 30].all():
        return None
    raw = int.from_bytes(np.packbits(bits[start : start + 30]).tobytes(), "big") >> 2
    p, q = int(bits[start - 2]), int(bits[start - 1])
    data = (raw >> 6) ^ (0xFFFFFF if q else 0)
    parity = 0
    for prior, mask in zip((p, q, p, q, q, p), _PARITY_MASKS, strict=True):
        parity = (parity << 1) | ((prior + (data & mask).bit_count()) & 1)
    return data if (raw & 63) == parity else None


def _frame(bits, good, start: int) -> _Frame | None:
    header = _word(bits, good, start)
    if header is None or header >> 16 != 0x66:
        return None
    kind = header >> 10 & 63
    if kind not in _TYPES:
        return None
    second = _word(bits, good, start + 30)
    if second is None:
        return None
    z_count, words = second >> 11, second >> 3 & 31
    stop = start + 30 * (2 + words)
    if z_count >= 6000 or stop > len(bits) or (words > 1 if kind == 6 else words == 0):
        return None
    payload = []
    for i in range(start + 60, stop, 30):
        data = _word(bits, good, i)
        if data is None or (kind == 6 and data not in (0xAAAAAA, 0x555555)):
            return None
        payload.append(data)
    return _Frame(
        start,
        stop,
        header & 1023,
        kind,
        words,
        z_count,
        second >> 8 & 7,
        second & 7,
        header,
        second,
        tuple(payload),
    )


def _frames(turns) -> Iterator[_Frame]:
    bits = turns > 0
    good = abs(abs(turns) - 1) <= 0.45  # Reject flat, ambiguous and badly centred symbols.
    if len(bits) < 182:
        return
    preamble = np.zeros(len(bits) - 7, np.uint8)
    for i in range(8):
        preamble = (preamble << 1) | bits[i : i + len(preamble)]
    # The previous word's final parity bit also inverts the preamble on air.
    hits = np.flatnonzero(preamble[2:] == np.where(bits[1 : len(preamble) - 1], 0x99, 0x66))
    ends: dict[int, tuple[_Frame, ...]] = {}
    emitted: set[int] = set()
    for hit in hits:
        start = int(hit) + 2
        frame = _frame(bits, good, start)
        if frame is None:
            continue
        earlier = ends.get(start, ())
        chain = (*earlier, frame) if earlier and frame.follows(earlier[-1]) else (frame,)
        ends[frame.stop] = chain[-2:]
        if len(chain) == 3:
            for member in chain:
                if member.start not in emitted:
                    emitted.add(member.start)
                    yield member


def read(
    iq: NDArray[np.complex64], rate: int, mode: str, context=None
) -> Iterator[tuple[float, str, dict]]:
    """Yield parity-checked headers only in runs of three adjacent messages.

    Supply isolated, tuned IQ with normal spectral polarity, at least two
    symbols before the first header and stable timing and frequency over the run.
    """
    if mode not in MODES or rate < _RATE or iq.ndim != 1:
        raise ValueError("expected dgps IQ at 1.6 kHz or more")
    if len(iq) < rate * 0.91 or not np.isfinite(iq).all():
        return
    common = math.gcd(rate, _RATE)
    x = iq if rate == _RATE else resample_poly(iq, _RATE // common, rate // common)
    # Linked 30-bit words each carry six parity bits; count 40 effective bits
    # including the fixed header and message-type checks.
    certainty = label(
        context,
        seconds=len(x) / _RATE,
        bits=40.0,
        trials_per_second=6400.0,
    )
    # Sum phase increments over each symbol. A nominal MSK turn is ±pi/2.
    turns = np.angle(x[1:] * x[:-1].conj())
    phase = np.r_[0, np.cumsum(turns, dtype=np.float64)] / (np.pi / 2)
    hits = []
    for baud in _BAUDS:
        step = _RATE // baud
        for lead in range(step):
            symbols = np.diff(phase[lead::step])
            # Each turn includes the same carrier error. Use the two tone
            # populations rather than the mean, which depends on the data.
            low, high = np.percentile(symbols, [10, 90])
            centre = (low + high) / 2
            if abs(centre * baud / 4) > _MAX_OFFSET_HZ or abs(high - low - 2) > 0.7:
                continue
            symbols -= centre
            for frame in _frames(symbols):
                error = float(np.mean(abs(abs(symbols[frame.start : frame.stop]) - 1)))
                hits.append((lead + frame.start * step, error, baud, frame))
    # Different sample phases can read the same word. Keep the best fit
    # within one symbol, never merging the starts of successive messages.
    groups: list[tuple[int, float, int, _Frame]] = []
    edge = 0
    for hit in sorted(hits, key=lambda h: h[0]):
        if groups and hit[0] - edge >= _RATE / max(hit[2], groups[0][2]):
            first, _, baud, frame = min(groups, key=lambda h: h[1])
            yield first / _RATE, "RTCM word parity", frame.fields(baud, certainty)
            groups.clear()
        if not groups:
            edge = hit[0]
        groups.append(hit)
    if groups:
        first, _, baud, frame = min(groups, key=lambda h: h[1])
        yield first / _RATE, "RTCM word parity", frame.fields(baud, certainty)
