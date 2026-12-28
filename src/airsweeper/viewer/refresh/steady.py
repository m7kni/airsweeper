"""Lines that never stop and carry no data, told apart from real transmitters by a clock.

A transmitter can also be a bare carrier: a beacon, a broadcast between words, an idle base
station. The stored values cannot tell that from a clock line. So a line needs a second,
independent sign: a place that fits the receiver's sample rate or a common clock frequency.
Most channels do not have one. Even then this says what the line fits, not what made it.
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
