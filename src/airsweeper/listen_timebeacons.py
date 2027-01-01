"""Read ordinary MSF and DCF77 AM minutes from centred, isolated complex IQ.

Sources: NPL, MSF 60 kHz Time and Date Code (March 2019); PTB, DCF77 time
code (including the coding diagram). The phase-modulated DCF77 code and
leap minutes are not read. No century, clock discipline or source identity
is inferred. A parity check is not authentication.
"""

from collections.abc import Iterator
from datetime import datetime, timedelta
from itertools import pairwise
from typing import NamedTuple

import numpy as np
from numpy.typing import NDArray

NAME = "listen_timebeacons"
VERSION = 1
MODES = ("msf60", "dcf77")

# Tolerances for the receiver, not properties of either transmitted code.
_ENVELOPE_RATE = 100
_TOLERANCE = 0.035


class _Clock(NamedTuple):
    time: datetime  # A surrogate century for calendar arithmetic only.
    weekday: int  # ISO numbering, not dependent on the surrogate century.
    offset: int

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
    try:
        year, month, day, hour, minute = (
            _bcd(a[lo:hi], msb=True)
            for lo, hi in ((17, 25), (25, 30), (30, 36), (39, 45), (45, 52))
        )
        return _Clock(datetime(2000 + year, month, day, hour, minute), weekday or 7, 60 * b[58])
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
        return _Clock(datetime(2000 + year, month, day, hour, minute), weekday, 60 + 60 * a[17])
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


def read(iq: NDArray[np.complex64], rate: int, mode: str) -> Iterator[tuple[float, str, dict]]:
    """Yield the onset and time fields of each minute in a coherent checked pair.

    Use at least two complete minutes plus the closing marker. Values are the
    following minute's civil time, not the time when sample zero was recorded.
    A pair crossing a civil-time offset change is not used for confirmation.
    """
    if mode not in MODES or rate < 1000 or iq.ndim != 1:
        raise ValueError("expected msf60 or dcf77 IQ at 1 kHz or more")
    if len(iq) < 120 * rate:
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
    previous = None
    sent = False
    for first, value in minutes:
        if previous is not None and value is not None:
            earlier, old = previous
            if abs(first - earlier - 60) <= _TOLERANCE and value.follows(old):
                if not sent:
                    yield earlier, check, old.fields(mode)
                yield first, check, value.fields(mode)
                previous, sent = (first, value), True
                continue
        previous, sent = (first, value) if value is not None else None, False
