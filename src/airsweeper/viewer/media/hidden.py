"""Which samples of a channel are encrypted. The only place that decides it.

Everything is a range of samples of the recording, from its first sample up to but without its last.
A clip may only be given out if none of the samples it holds is in a range from here.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

Range = tuple[int, int]

CARRIER = 6250  # Hz. One signal is read at several tunings up to this far apart
REACH = 5 * CARRIER  # Hz. Calls as far as this can show that one on the channel was read both ways
CUT = 3.0  # seconds. Clips are cut this far from encrypted samples, such as in a pause between two calls
# A DMR burst lasts 30 ms, and its time is that of the sync in its middle. The next one in its slot
# comes 60 ms after it.
_BEFORE, _BURST = 0.015, 0.06
_SINGLE = ("CSBK", "privacy header", "voice link header", "voice link terminator")
# A data header stands for its whole packet: at most 127 blocks follow, one in each 60 ms.
_PACKET = 128 * _BURST


@dataclass(frozen=True, slots=True)
class Heard:
    """A call, or an encrypted or protected message, on or near a channel."""

    id: int
    freq_hz: int
    first: int
    stop: int
    encrypted: bool
    slot: str | None = None
    source: str | None = None
    target: str | None = None


def reach(
    first: int, seconds: float | None, rate_hz: int, call: bool, protocol: str, frame: str
) -> Range:
    """The samples an item can occupy, with a finite burst window when its length is unknown."""
    if seconds and seconds > 0:
        return first, first + max(1, -int(-seconds * rate_hz // 1))
    if call or protocol != "dmr":
        return first, first + max(1, round(CUT * rate_hz))
    longest = _BURST if frame in _SINGLE else _PACKET
    return first - round(_BEFORE * rate_hz), first + round(longest * rate_hz)


def _overlap(a: Heard, b: Heard) -> bool:
    return a.first < b.stop and b.first < a.stop


def _same(a: Heard, b: Heard) -> bool:
    """One transmission read twice, at another tuning but never in another known DMR slot."""
    parties = a.source, a.target
    return (
        all(parties)
        and a.source != a.target
        and parties == (b.source, b.target)
        and abs(a.freq_hz - b.freq_hz) <= 2 * CARRIER
        and (a.slot is None or b.slot is None or a.slot == b.slot)
        and _overlap(a, b)
    )


def _separate(a: Heard, b: Heard) -> bool:
    """Two signals that can be there at once. On one carrier that takes two different DMR slots."""
    if abs(a.freq_hz - b.freq_hz) > CARRIER:
        return True
    return bool(a.slot and b.slot and a.slot != b.slot)


def union(ranges: Iterable[Range]) -> list[Range]:
    found: list[Range] = []
    for first, stop in sorted(ranges):
        if found and first <= found[-1][1]:
            found[-1] = found[-1][0], max(stop, found[-1][1])
        elif first < stop:
            found.append((first, stop))
    return found


def _less(whole: Range, holes: list[Range]) -> list[Range]:
    """What is left of a range. The holes are in order and do not overlap."""
    first, stop = whole
    left = []
    for a, b in holes:
        if a > first:
            left.append((first, min(a, stop)))
        first = max(first, b)
        if first >= stop:
            break
    if first < stop:
        left.append((first, stop))
    return [(a, b) for a, b in left if a < b]


def hidden(heard: Iterable[Heard], freq_hz: int) -> tuple[list[Range], set[int]]:
    """The encrypted samples of a channel, and the items that are encrypted.

    An encrypted item hides all its samples but those in which a clear call is on the air as a
    signal of its own. A call that was read both as clear and as encrypted is encrypted.
    """
    items = list(heard)
    secret = [one for one in items if one.encrypted]
    clear = [one for one in items if not one.encrypted]
    for one in secret:  # it grows, so what was read twice is found through any number of steps
        twins = [other for other in clear if _same(one, other)]
        secret.extend(twins)
        clear = [other for other in clear if other not in twins]
    on = lambda one: abs(one.freq_hz - freq_hz) <= CARRIER
    ranges = []
    for one in filter(on, secret):
        beside = [
            (other.first, other.stop)
            for other in clear
            if on(other) and _overlap(one, other) and _separate(one, other)
        ]
        ranges += _less((one.first, one.stop), union(beside))
    return union(ranges), {one.id for one in secret}
