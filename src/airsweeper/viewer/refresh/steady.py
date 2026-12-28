"""Lines that carry no data, told apart from real transmitters by a second, independent sign.

A transmitter can also be a bare carrier: a beacon, a broadcast between words, an idle base
station. The stored values cannot tell that from a clock line. So a line that never stops needs
a place that fits the receiver's sample rate or a common clock frequency. Most channels do not
have one. A line that keeps breaking off needs several others that stop and start at the same
moments: separate transmitters do not. Even then this says what fits, not what made the line.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterable, Sequence

# Each limit was set on stored rows and then compared with the samples of the same recordings.
SAME = 1_500  # Hz between two readings of one line. The harvest cuts it at several tunings.
FILL = 0.9  # share of the recording that the line must fill
LEAST = 20.0  # seconds. A shorter recording cannot show that a line never stops.
BESIDE = 9_375  # Hz to a checked signal: its own 12.5 kHz channel and half of the next
RECEIVER = 1_000  # Hz from a tenth or three tenths of the sample rate beside the centre
CRYSTAL = 12e-6  # share of the frequency. A wider limit would take in ordinary channels.
READING = 300  # Hz, how far a reading may lie from its line

# Lines from one source break off together. The energy is timed in steps of 5 ms at both edges.
PAUSE = 4_000  # µs. A line that never stops is cut into readings that only just meet.
BREAKS = 8  # breaks in a line, so that a chance match of all of them is out of the question
ON = 0.5  # share of the time from its first to its last reading that the line must be on
EDGE = 12_500  # µs between the edges of two breaks
SHARED = 0.8  # share of its breaks that another line must have too
OTHERS = 3  # lines that share the breaks
APART = 12_500  # Hz between them, or one strong line shows in several cuts
REACH = 100_000  # Hz from the lowest to the highest, more than one narrow transmitter takes up

# Steps are wide, so about one place in five hundred or fewer fits one by chance. Finer grids fit
# ordinary channels too often to say anything about one line.
CLOCKS = {"27 MHz": 27e6, "148.5 MHz": 148.5e6, "25 MHz": 25e6}


def places(rows: Iterable[tuple[int, int, int]], seconds: float | None) -> list[int]:
    """Frequencies whose readings together fill the recording. Rows are Hz, start and length in µs."""
    if not seconds or seconds < LEAST:
        return []
    by_hz: dict[int, list[tuple[int, int]]] = defaultdict(list)
    for hz, start, length in rows:
        by_hz[hz].append((start, start + length))
    heard = sorted(by_hz)
    steady = []
    for hz in heard:
        near = heard[bisect_left(heard, hz - SAME) : bisect_right(heard, hz + SAME)]
        end = filled = 0
        for start, stop in sorted(span for other in near for span in by_hz[other]):
            if stop > end:
                filled += stop - max(start, end)
                end = stop
        if filled >= FILL * seconds * 1e6:
            steady.append(hz)
    return steady


def _breaks(spans: Iterable[tuple[int, int]]) -> tuple[list[tuple[int, int]], float]:
    """The pauses between readings of one line, and the share of its time that it is on."""
    ordered = sorted(spans)
    first, end = ordered[0]
    pauses = []
    for start, stop in ordered[1:]:
        if start - end >= PAUSE:
            pauses.append((end, start))
        end = max(end, stop)
    off = sum(b - a for a, b in pauses)
    return pauses, 1 - off / (end - first)


def _share(breaks: list[tuple[int, int]], other: list[tuple[int, int]]) -> float:
    """The share of the breaks that the other line has at the same moments."""
    found = 0
    for stop, start in breaks:
        near = bisect_left(other, (stop - EDGE, 0))
        while near < len(other) and other[near][0] <= stop + EDGE:
            if abs(other[near][1] - start) <= EDGE:
                found += 1
                break
            near += 1
    return found / len(breaks)


def together(rows: Iterable[tuple[int, int, int]]) -> list[int]:
    """Frequencies of lines that break off with several others. Rows are Hz, start and length in µs."""
    by_hz: dict[int, list[tuple[int, int]]] = defaultdict(list)
    for hz, start, length in rows:
        by_hz[hz].append((start, start + length))
    groups: list[list[int]] = []
    for hz in sorted(by_hz):
        if groups and hz - groups[-1][0] <= SAME:
            groups[-1].append(hz)
        else:
            groups.append([hz])
    broken = []
    for group in groups:
        breaks, on = _breaks(span for hz in group for span in by_hz[hz])
        if len(breaks) >= BREAKS and on >= ON:
            broken.append((group, breaks))
    if len(broken) <= OTHERS:
        return []
    found: list[int] = []
    for group, breaks in broken:
        hz = group[0]
        same = [
            other[0]
            for other, theirs in broken
            if abs(other[0] - hz) >= APART and _share(breaks, theirs) >= SHARED
        ]
        # Lines close to each other count once. The last one counted can always be the highest.
        others: list[int] = []
        for other in same:
            if not others or other - others[-1] >= APART:
                others.append(other)
        if len(others) >= OTHERS and max(*same, hz) - min(*same, hz) >= REACH:
            found += group
    return found


def _clock(hz: int) -> str | None:
    for name, step in CLOCKS.items():
        harmonic = round(hz / step)
        if harmonic and abs(hz - harmonic * step) <= hz * CRYSTAL + READING:
            return name
    return None


def lines(
    places: Iterable[int], centre: int | None, rate: float | None
) -> dict[int, tuple[str, str | None]]:
    """The reason and the clock for each steady place in Hz that fits one."""
    found: dict[int, tuple[str, str | None]] = {}
    for hz in places:
        away = abs(hz - centre) if centre and rate else None
        if away and rate and min(abs(away - rate / 10), abs(away - rate * 3 / 10)) <= RECEIVER:
            found[hz] = "receiver", None
        elif clock := _clock(hz):
            found[hz] = "steady", clock
    return found


def beside(hz: int, checked: Sequence[int]) -> bool:
    """Whether a checked signal lies next to this place. The frequencies are in order."""
    nearest = bisect_left(checked, hz - BESIDE)
    return nearest < len(checked) and checked[nearest] <= hz + BESIDE
