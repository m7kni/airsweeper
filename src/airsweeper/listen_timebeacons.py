"""Read MSF, DCF77 and TDF 162 kHz minutes from centred, isolated complex IQ.

Sources: NPL, MSF 60 kHz Time and Date Code (March 2019); PTB, DCF77 time
code (including the coding diagram); ANFR/CNES TDF 162 kHz time code.
The phase-modulated DCF77 code and leap minutes are not read. No century,
clock discipline or source identity is inferred. A parity check is not
authentication.
"""

from collections.abc import Iterator
from datetime import datetime, timedelta
from itertools import pairwise
from math import gcd
from typing import NamedTuple

import numpy as np
from numpy.typing import NDArray
from scipy.signal import resample_poly

from airsweeper.listen_noise import label

NAME = "listen_timebeacons"
VERSION = 3
MODES = ("msf60", "dcf77", "tdf162")

# Tolerances for the receiver, not properties of either transmitted code.
_ENVELOPE_RATE = 100
_TOLERANCE = 0.035
_TDF_RATE = 4000
_TDF_STEP = 100  # 25 ms subframes at 4 kHz.


class _Clock(NamedTuple):
    time: datetime  # A surrogate century for calendar arithmetic only.
    weekday: int  # ISO numbering, not dependent on the surrogate century.
    offset: int
    details: tuple[tuple[str, object], ...] = ()

    def follows(self, earlier: _Clock) -> bool:
        following = earlier.time + timedelta(minutes=1)
        weekday = (
            (earlier.weekday % 7 + 1) if following.day != earlier.time.day else earlier.weekday
        )
        return (
            self.offset == earlier.offset
            and self.weekday == weekday
            and self.time == following.replace(year=2000 + following.year % 100)
        )

    def fields(self, mode: str) -> dict:
        return {
            "type": mode,
            "year_of_century": self.time.year % 100,
            "month": self.time.month,
            "day": self.time.day,
            "weekday": self.weekday,
            "hour": self.time.hour,
            "minute": self.time.minute,
            "utc_offset_minutes": self.offset,
            **dict(self.details),
        }


def _bcd(bits: list[int], *, msb: bool) -> int:
    if msb:
        bits = bits[::-1]
    units = sum(b << i for i, b in enumerate(bits[:4]))
    tens = sum(b << i for i, b in enumerate(bits[4:]))
    if units > 9 or tens > 9:
        raise ValueError("invalid BCD digit")
    return 10 * tens + units


def _msf(a: list[int], b: list[int]) -> _Clock | None:
    if a[52:60] != [0, 1, 1, 1, 1, 1, 1, 0]:
        return None
    if any(
        (sum(a[lo:hi]) + b[p]) % 2 != 1
        for lo, hi, p in ((17, 25, 54), (25, 36, 55), (36, 39, 56), (39, 52, 57))
    ):
        return None
    weekday = _bcd(a[36:39], msb=True)
    if weekday > 6:
        return None
    positive = [int(bit) for bit in b[1:9]]
    negative = [int(bit) for bit in b[9:17]]
    dut1 = None
    if not (any(positive) and any(negative)):
        count = sum(positive)
        if positive == [1] * count + [0] * (8 - count):
            dut1 = round(count * 0.1, 1)
        count = sum(negative)
        if count and negative == [1] * count + [0] * (8 - count):
            dut1 = round(-count * 0.1, 1)
    try:
        year, month, day, hour, minute = (
            _bcd(a[lo:hi], msb=True)
            for lo, hi in ((17, 25), (25, 30), (30, 36), (39, 45), (45, 52))
        )
        return _Clock(
            datetime(2000 + year, month, day, hour, minute),
            weekday or 7,
            60 * b[58],
            (
                ("dut1", dut1),
                ("dut1_bits", positive + negative),
                ("summer_time_warning", bool(b[53])),
                ("summer_time", bool(b[58])),
            ),
        )
    except ValueError:
        return None


def _dcf(a: list[int]) -> _Clock | None:
    if a[0] or not a[20] or a[17] == a[18]:
        return None
    if any(sum(a[lo:hi]) % 2 for lo, hi in ((21, 29), (29, 36), (36, 59))):
        return None
    weekday = _bcd(a[42:45], msb=False)
    if weekday == 0:
        return None
    try:
        minute, hour, day, month, year = (
            _bcd(a[lo:hi], msb=False)
            for lo, hi in ((21, 28), (29, 35), (36, 42), (45, 50), (50, 58))
        )
        return _Clock(
            datetime(2000 + year, month, day, hour, minute),
            weekday,
            60 + 60 * a[17],
            (
                ("weather_bits", [int(bit) for bit in a[1:15]]),
                ("r", bool(a[15])),
                ("a1", bool(a[16])),
                ("z1", bool(a[17])),
                ("z2", bool(a[18])),
                ("a2", bool(a[19])),
            ),
        )
    except ValueError:
        return None


def _tdf(bits: list[int]) -> _Clock | None:
    if bits[0] or not bits[20] or bits[17] == bits[18] or bits[19] or any(bits[7:13]):
        return None
    if any(sum(bits[lo:hi]) % 2 for lo, hi in ((21, 29), (29, 36), (36, 59))):
        return None
    weight = bits[3] * 2 + bits[4] * 4 + bits[5] * 8 + bits[6] * 16
    if sum(bits[21:59]) != weight:
        return None
    weekday = _bcd(bits[42:45], msb=False)
    if not 1 <= weekday <= 7:
        return None
    try:
        minute, hour, day, month, year = (
            _bcd(bits[lo:hi], msb=False)
            for lo, hi in ((21, 28), (29, 35), (36, 42), (45, 50), (50, 58))
        )
        return _Clock(
            datetime(2000 + year, month, day, hour, minute),
            weekday,
            60 + 60 * bits[17],
            (
                ("a1", bool(bits[16])),
                ("z1", bool(bits[17])),
                ("z2", bool(bits[18])),
                ("positive_leap_warning", bool(bits[1])),
                ("negative_leap_warning", bool(bits[2])),
                ("holiday_tomorrow", bool(bits[13])),
                ("holiday_today", bool(bits[14])),
                ("hamming_weight", weight),
            ),
        )
    except ValueError:
        return None


def _dcf_minutes(starts, stops) -> Iterator[tuple[float, _Clock | None]]:
    # The unmodulated last second makes a two-second gap before second zero.
    gap = abs(starts[59:] - starts[58:-1] - 2) <= _TOLERANCE
    for at in np.flatnonzero(gap & (abs(starts[59:] - starts[:-59] - 60) <= _TOLERANCE)):
        first = float(starts[at])
        part = slice(at, at + 59)
        if np.any(abs(starts[part] - first - np.arange(59)) > _TOLERANCE):
            yield first, None
            continue
        widths = stops[part] - starts[part]
        a = (widths > 0.15).astype(int)
        if np.any(abs(widths - (1 + a) / 10) > _TOLERANCE):
            yield first, None
            continue
        yield first, _dcf(a.tolist())


# For each A/B combination, the complete set of low intervals inside a second.
_MSF_SHAPES = (
    ((0, 0.1),),
    ((0, 0.1), (0.2, 0.3)),
    ((0, 0.2),),
    ((0, 0.3),),
)


def _msf_minutes(starts, stops) -> Iterator[tuple[float, _Clock | None]]:
    markers = starts[abs(stops - starts - 0.5) <= _TOLERANCE]
    for first, next_marker in pairwise(markers):
        if abs(next_marker - first - 60) > _TOLERANCE:
            yield float(first), None
            continue
        # Assign even the detached B pulse to the second that owns it.
        boundaries = np.searchsorted(starts, first + np.arange(61) - 0.5)
        if boundaries[1] != boundaries[0] + 1:  # No extra pulse in second zero.
            yield float(first), None
            continue
        a, b = [0], [0]
        for second, (lo, hi) in enumerate(pairwise(boundaries[1:]), 1):
            if not 1 <= hi - lo <= 2:
                break
            edges = np.column_stack((starts[lo:hi], stops[lo:hi])) - (first + second)
            for code, shape in enumerate(_MSF_SHAPES):
                if len(shape) == len(edges) and np.all(abs(edges - shape) <= _TOLERANCE):
                    a.append(code >> 1)
                    b.append(code & 1)
                    break
            else:
                break
        yield float(first), _msf(a, b) if len(a) == 60 else None


_TDF_PATTERNS = {
    0: np.array([1, -1, -1, 1] + [0] * 36),
    1: np.array([1, -1, -1, 1, 1, -1, -1, 1] + [0] * 32),
}


def _tdf_minutes(iq: NDArray[np.complex64], rate: int) -> list[tuple[float, _Clock]]:
    if len(iq) < 60 * rate or not np.isfinite(iq).all():
        return []
    common = gcd(rate, _TDF_RATE)
    x = iq if rate == _TDF_RATE else resample_poly(iq, _TDF_RATE // common, rate // common)
    found: dict[tuple[datetime, int], tuple[float, float, _Clock]] = {}
    for offset in range(_TDF_STEP):
        count = (len(x) - offset) // _TDF_STEP
        if count < 60 * 40:
            continue
        blocks = x[offset : offset + count * _TDF_STEP].reshape(count, _TDF_STEP).mean(axis=1)
        if not np.isfinite(blocks).all():
            continue
        alignment = float(np.mean(np.abs(blocks)))
        phase = np.unwrap(np.angle(blocks))
        increments = np.diff(phase)
        if not len(increments):
            continue
        increments -= np.median(increments)
        q = np.zeros(count, dtype=np.int8)
        q[1:] = np.where(increments > 0.5, 1, np.where(increments < -0.5, -1, 0))
        if q[1:].any():
            # A capture that starts inside the first ramp has no prior phase sample.
            q[0] = 1
        zero = (q == 0).astype(np.int8)
        edges = np.flatnonzero(np.diff(np.r_[0, zero, 0]))
        for run_start, run_end in zip(edges[::2], edges[1::2], strict=True):
            if run_end - run_start < 40:
                continue
            marker = int(run_end) - 40
            start = marker - 59 * 40
            if start < 0:
                continue
            bits: list[int] = []
            for second in range(59):
                pattern = q[start + second * 40 : start + (second + 1) * 40]
                if np.array_equal(pattern, _TDF_PATTERNS[1]):
                    bits.append(1)
                elif np.array_equal(pattern, _TDF_PATTERNS[0]):
                    bits.append(0)
                else:
                    break
            if len(bits) != 59:
                continue
            value = _tdf(bits)
            if value is None:
                continue
            delay = (offset + start * _TDF_STEP) / _TDF_RATE
            key = (value.time, value.offset)
            if key not in found or alignment > found[key][1]:
                found[key] = (delay, alignment, value)
    return sorted(((delay, value) for delay, _, value in found.values()), key=lambda row: row[0])


def read(
    iq: NDArray[np.complex64], rate: int, mode: str, context=None
) -> Iterator[tuple[float, str, dict]]:
    """Yield the onset and time fields of every complete, parity-checked minute.

    Use one complete minute plus its closing marker. Values are the following
    minute's civil time, not the time when sample zero was recorded.
    """
    if mode not in MODES or rate < 1000 or iq.ndim != 1:
        raise ValueError("expected msf60, dcf77 or tdf162 IQ at 1 kHz or more")
    # Fixed markers, BCD range constraints, parity bits and the TDF weight
    # check are counted conservatively as 40 effective bits per recording.
    certainty = label(
        context,
        seconds=len(iq) / rate,
        bits=40.0,
        trials_per_second=4000.0 if mode == "tdf162" else 1000.0,
    )
    if mode == "tdf162":
        for first, value in _tdf_minutes(iq, rate):
            yield (
                first,
                "even parity and Hamming weight",
                {**value.fields(mode), "certainty": certainty},
            )
        return
    if len(iq) < 60 * rate:
        return
    block = round(rate / _ENVELOPE_RATE)
    envelope = abs(iq[: len(iq) // block * block]).reshape(-1, block).mean(axis=1)
    if not np.isfinite(envelope).all():
        return
    low, high = np.percentile(envelope, [5, 80])
    if high <= 0 or low > high * 0.55:
        return
    down = envelope < (low + high) / 2
    edges = np.flatnonzero(np.diff(np.r_[False, down, False])) * (block / rate)
    starts, stops = edges[::2], edges[1::2]
    minutes = _msf_minutes(starts, stops) if mode == "msf60" else _dcf_minutes(starts, stops)
    check = "odd parity" if mode == "msf60" else "even parity"
    for first, value in minutes:
        if value is not None:
            yield first, check, {**value.fields(mode), "certainty": certainty}
