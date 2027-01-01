"""Invented, centred IQ for the NPL MSF, PTB DCF77 and ITU-R M.823-3 formats."""

from collections.abc import Sequence

import numpy as np
from numpy.typing import NDArray


def _digits(value: int, width: int, *, msb: bool) -> list[int]:
    bcd = 16 * (value // 10) + value % 10
    places = range(width - 1, -1, -1) if msb else range(width)
    return [bcd >> p & 1 for p in places]


def _minute(mode: str, fields: tuple[int, ...]) -> list[tuple[int, int]]:
    year, month, day, weekday, hour, minute = fields
    if mode == "msf60":
        year_code = _digits(year, 8, msb=True)
        date = _digits(month, 5, msb=True) + _digits(day, 6, msb=True)
        week = _digits(weekday % 7, 3, msb=True)
        clock = _digits(hour, 6, msb=True) + _digits(minute, 7, msb=True)
        a = [0] * 17 + year_code + date + week + clock + [0, 1, 1, 1, 1, 1, 1, 0]
        b = [0] * 60
        b[1:3] = [1, 1]  # B-only amplitude reductions for a made-up DUT1.
        b[54:58] = [1 - sum(group) % 2 for group in (year_code, date, week, clock)]
        return list(zip(a, b, strict=True))
    minute_code, hour_code = _digits(minute, 7, msb=False), _digits(hour, 6, msb=False)
    date = (
        _digits(day, 6, msb=False)
        + _digits(weekday, 3, msb=False)
        + _digits(month, 5, msb=False)
        + _digits(year, 8, msb=False)
    )
    a = [0, 1, 0, 1] + [0] * 14 + [1, 0, 1]  # Nonzero ancillary bits, winter zone, time start.
    for group in (minute_code, hour_code, date):
        a.extend(group)
        a.append(sum(group) % 2)
    return [(bit, 0) for bit in a] + [(2, 0)]


def _tdf_bits(fields: tuple[int, ...]) -> list[int]:
    """The TDF 162 kHz minute code: DCF77 time bits plus a Hamming weight field."""
    year, month, day, weekday, hour, minute = fields
    minute_code = _digits(minute, 7, msb=False)
    hour_code = _digits(hour, 6, msb=False)
    date = (
        _digits(day, 6, msb=False)
        + _digits(weekday, 3, msb=False)
        + _digits(month, 5, msb=False)
        + _digits(year, 8, msb=False)
    )
    a = [0] * 60
    a[18] = 1  # Winter zone (Z2).
    a[20] = 1  # Start of time code.
    a[21:29] = [*minute_code, sum(minute_code) % 2]
    a[29:36] = [*hour_code, sum(hour_code) % 2]
    a[36:59] = [*date, sum(date) % 2]
    weight = sum(a[21:59])
    for bit in range(4):
        a[3 + bit] = (weight // 2 >> bit) & 1
    a[59] = 2  # Unmodulated minute marker.
    return a


def _tdf_iq(
    rate: int,
    minutes: Sequence[tuple[int, ...]],
    flips: Sequence[tuple[int, int, int]],
    lead: float,
) -> NDArray[np.complex64]:
    first = round(lead * rate)
    iq = np.ones(first + rate * (len(minutes) * 60 + 1), np.complex64)
    phase = {}
    for bit, increments in (
        (0, [1, -1, -1, 1]),
        (1, [1, -1, -1, 1, 1, -1, -1, 1]),
        (2, []),
    ):
        steps = np.zeros(40) if bit == 2 else np.cumsum(increments + [0] * (40 - len(increments)))
        phase[bit] = steps[np.arange(rate) * 40 // rate]
    for minute, fields in enumerate([*minutes, minutes[-1]]):
        marks = _tdf_bits(fields)
        for index, second, bit in flips:
            if index == minute and bit == 0:
                marks[second] ^= 1
        for second, value in enumerate(marks[: 1 if minute == len(minutes) else 60]):
            at = first + (minute * 60 + second) * rate
            iq[at : at + rate] = np.exp(1j * phase.get(value, phase[2]))
    return iq


def clock_iq(
    mode: str,
    rate: int,
    minutes: Sequence[tuple[int, ...]],
    *,
    flips: Sequence[tuple[int, int, int]] = (),
    lead: float = 0.437,
) -> NDArray[np.complex64]:
    """Make regular minutes; flips are (minute index, second, A/B index) after parity."""
    if mode == "tdf162":
        return _tdf_iq(rate, minutes, flips, lead)
    first = round(lead * rate)
    iq = np.ones(first + rate * (len(minutes) * 60 + 1), np.complex64)
    tg = rate // 10
    low = 0.15 if mode == "dcf77" else 0
    for minute, fields in enumerate([*minutes, minutes[-1]]):
        marks = [list(m) for m in _minute(mode, fields)]
        for index, second, bit in flips:
            if index == minute:
                marks[second][bit] ^= 1
        for second, (a, b) in enumerate(marks[: 1 if minute == len(minutes) else 60]):
            at = first + (minute * 60 + second) * rate
            if mode == "msf60" and second == 0:
                iq[at : at + 5 * tg] = 0
            elif a != 2:
                iq[at : at + tg] = low
                if a:
                    iq[at + tg : at + 2 * tg] = low
                if b:
                    iq[at + 2 * tg : at + 3 * tg] = low
    return iq


# The IS-GPS-200N source-bit equations, written as position lists rather than masks.
_PARITY_POSITIONS = (
    (1, 2, 3, 5, 6, 10, 11, 12, 13, 14, 17, 18, 20, 23),
    (2, 3, 4, 6, 7, 11, 12, 13, 14, 15, 18, 19, 21, 24),
    (1, 3, 4, 5, 7, 8, 12, 13, 14, 15, 16, 19, 20, 22),
    (2, 4, 5, 6, 8, 9, 13, 14, 15, 16, 17, 20, 21, 23),
    (1, 3, 5, 6, 7, 9, 10, 14, 15, 16, 17, 18, 21, 22, 24),
    (3, 5, 6, 8, 9, 10, 11, 13, 15, 19, 22, 23, 24),
)


def _rtcm_word(data: list[int], p: int, q: int) -> list[int]:
    parity = [
        (prior + sum(data[i - 1] for i in positions)) % 2
        for prior, positions in zip((p, q, p, q, q, p), _PARITY_POSITIONS, strict=True)
    ]
    return [bit ^ q for bit in data] + parity


def dgps_bits(
    *,
    sequences: Sequence[int] = (7, 0, 1),
    messages: Sequence[dict] | None = None,
) -> NDArray[np.uint8]:
    """Make successive RTCM 2.x frames.

    By default this makes Type 6 null messages, each with one alternating-bit
    fill word. ``messages`` may instead supply dicts with ``kind``, ``station``,
    ``z_count``, ``sequence``, ``health`` and ``data`` (24-bit words).
    """
    if messages is None:
        messages = [
            {
                "kind": 6,
                "station": 0,
                "z_count": 1234,
                "sequence": sequence,
                "health": 6,
                "data": [0xAAAAAA],
            }
            for sequence in sequences
        ]
    stream = [1, 1]  # Invented previous word's final two bits, not part of the first frame.
    for message in messages:
        kind = int(message.get("kind", 6))
        station = int(message.get("station", 0))
        z_count = int(message.get("z_count", 1234))
        sequence = int(message.get("sequence", 0))
        health = int(message.get("health", 6))
        words = [int(word) for word in message.get("data", ())]
        header = f"01100110{kind & 63:06b}{station & 1023:010b}"
        second = f"{z_count & 0x1FFF:013b}{sequence & 7:03b}{len(words) & 31:05b}{health & 7:03b}"
        for value in (header, second, *(f"{word & 0xFFFFFF:024b}" for word in words)):
            p, q = stream[-2:]
            stream.extend(_rtcm_word(list(map(int, value)), p, q))
    return np.array(stream, dtype=np.uint8)


def msk_iq(
    bits: NDArray[np.uint8], rate: int, baud: int, *, offset_hz: float = 0, lead: int = 17
) -> NDArray[np.complex64]:
    """Render ITU polarity MSK with a nonzero initial phase and sample offset."""
    tones = (2.0 * bits - 1) * baud / 4
    freq = np.r_[np.zeros(lead), np.repeat(tones, rate // baud), np.zeros(rate // baud)]
    phase = 0.9 + 2 * np.pi * np.r_[0, np.cumsum(freq[:-1] + offset_hz)] / rate
    return np.exp(1j * phase).astype(np.complex64)
