"""Which readings are of the same call. The only place that decides it.

The harvest reads one signal at several tunings, and the encryption flag is not decoded at each of
them. Readings of one call are found by what one radio can do: a radio sends to one target, in one
slot of one carrier, once at a time. If one reading of a call is encrypted, they all are.

A call without both parties cannot be told from another one, so it keeps its own state.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

# Half of the narrowest channel step, 6.25 kHz. Two readings closer than this are of one carrier.
CARRIER = 3125
# Estimated times let one call run into the next of the same radio. A real copy shares more.
SHARE = 0.5
CUT = 2  # seconds. Each window of the harvest begins and ends at a multiple of this
READ = 60  # seconds. Voice is decoded for so long at once, so the flag mostly changes here
EDGE = 0.0005  # seconds. Two parts of a call that was cut meet within this
MARGIN = 0.12  # seconds. How far the DMR reader lets a checked burst lie from its call
BURST = 0.0275  # seconds. The length that the DMR reader gives to a burst
UNKNOWN = frozenset({"", "0", "none", "unknown"})


@dataclass(frozen=True, slots=True)
class Reading:
    encrypted: bool | None
    protocol: str
    freq_hz: int
    start: float  # seconds from the start of the recording
    seconds: float
    slot: int | None
    source: str
    target: str
    basis: str | None = None  # the reader's "time_basis"
    headers: int | None = None  # how many the speech decoder counted in its call
    single: bool | None = None  # the reader's "burst". An earlier release does not say
    previous: float | None = None  # where the part before it starts, if a very long call was split
    colour: int | None = None
    group: bool | None = None
    evidence: str | None = None
    voice_runs: tuple[tuple[float, float], ...] = ()

    @property
    def intervals(self) -> tuple[tuple[float, float], ...]:
        """Observed recording times, or the original interval for untimed and older rows."""
        return self.voice_runs or ((self.start, self.stop),)

    @property
    def stop(self) -> float:
        return self.voice_runs[-1][1] if self.voice_runs else self.start + self.seconds

    @property
    def window(self) -> bool:
        """An indication without a time. It has the times of the whole transmission.

        Only such a row has the basis "range", and it never has speech of its own.
        """
        return bool(self.encrypted) and self.basis == "range"

    @property
    def burst(self) -> bool:
        """Checked bursts that the reader could give to no call, or to more than one.

        The store makes one row of a run of them, so the length does not tell. Nor does the basis:
        a decoded call that was timed by its header also has "link". But the speech decoder has
        counted the headers of its call, and there is no speech decoder behind a burst.
        """
        if not self.encrypted:
            return False
        if self.single is not None:
            return self.single
        return self.basis == "link" and self.headers is None


def reading(row: dict, rate: int) -> Reading:
    """A row of the harvest, before it is stored."""
    previous = row.get("previous_part_sample")
    return Reading(
        row.get("encrypted"),
        row["mode"],
        row["frequency_hz"],
        row["sample_offset"] / rate,
        row.get("seconds") or 0,
        row.get("slot") or None,
        str(row.get("source") or ""),
        str(row.get("destination") or ""),
        row.get("time_basis"),
        row.get("headers"),
        row.get("burst"),
        None if previous is None else previous / rate,
        row.get("colour"),
        row.get("group"),
        row.get("privacy_evidence"),
        tuple((start, end) for start, end in row.get("voice_runs", ())),
    )


def _carrier(a: Reading, b: Reading) -> bool:
    return abs(a.freq_hz - b.freq_hz) < CARRIER and (
        a.slot is None or b.slot is None or a.slot == b.slot
    )


def _same(a: Reading, b: Reading) -> bool:
    """Two readings, with the same parties, of one call."""
    if not _carrier(a, b):
        return False
    first, second = sorted((a, b), key=lambda one: one.start)
    # A single file may contain several disjoint runs. Only time shared
    # on air counts towards the overlap, never the pauses between runs.
    if a.voice_runs or b.voice_runs:
        shared = sum(
            max(0, min(end, stop) - max(start, begin))
            for start, end in a.intervals
            for begin, stop in b.intervals
        )
    else:
        shared = min(a.stop, b.stop) - second.start
    if shared > 0 and shared >= SHARE * min(a.seconds, b.seconds):
        return True
    # A missing duration can put both starts on the cut. Either reading can
    # then be the earlier part, regardless of the order in which they arrived.
    return _at_cut(first, second) or (first.start == second.start and _at_cut(second, first))


def _at_cut(first: Reading, second: Reading) -> bool:
    # The harvest can find the flag on one side of a cut only. Estimated times are laid end to end
    # in short steps, so two calls can meet at a cut by chance. They count at the rarer cuts only.
    if first.freq_hz != second.freq_hz or abs(second.start - first.stop) >= EDGE:
        return False
    if second.previous is not None and abs(second.previous - first.start) < EDGE:
        return True
    step = READ if second.basis == "elapsed" else CUT
    return abs(second.start - step * round(second.start / step)) < EDGE


def _signalled(mark: Reading, call: Reading) -> bool:
    """Whether an indication that is not tied to a call can be about this one."""
    if not _carrier(mark, call):
        return False
    if mark.burst:  # such as the header before the speech
        last = max(mark.start, mark.stop - BURST)  # the start of the last burst, as of the first
        return any(
            start - MARGIN <= last and mark.start <= end + MARGIN for start, end in call.intervals
        )
    return _same(mark, call)


def _identified(readings: Iterable[Reading]):
    known: dict[tuple[str, str, str], list[tuple[int, Reading]]] = defaultdict(list)
    for place, one in enumerate(readings):
        if one.source.lower() not in UNKNOWN and one.target.lower() not in UNKNOWN:
            known[one.protocol, one.source, one.target].append((place, one))
    return known.values()


def clear_copies(readings: Sequence[Reading], blocked: set[int]) -> set[int]:
    """Only a direct, identified DMR copy can confirm clear. Never chain a correction."""
    found = set()
    for group in _identified(readings):
        donors = [
            one
            for i, one in group
            if i not in blocked
            and one.protocol == "dmr"
            and one.encrypted is False
            and one.evidence not in ("clear copy", "stored clear copy")
        ]
        if not donors:
            continue
        loose = [mark for _, mark in group if mark.window or mark.burst]
        for i, one in group:
            if (
                i in blocked
                or one.encrypted is not None
                or one.slot not in (1, 2)
                or one.colour is None
                or any(_signalled(mark, one) for mark in loose)
            ):
                continue
            kinds = {
                other.group
                for other in donors
                if one.slot == other.slot
                and one.colour == other.colour
                and one.freq_hz != other.freq_hz
                and _same(one, other)
            }
            if len(kinds) == 1 and (one.group is None or one.group in kinds):
                found.add(i)
    return found


def twins(readings: Iterable[Reading]) -> set[int]:
    """Clear observations whose publication is restricted by an encrypted copy.

    This derived decision must not overwrite the observation's own verdict or audio.
    """
    found: set[int] = set()
    for group in _identified(readings):
        if any(one.encrypted for _, one in group) and not all(one.encrypted for _, one in group):
            found |= _twins(group)
    return found


def _twins(group: Sequence[tuple[int, Reading]]) -> set[int]:
    # A reader that cannot tie an indication to one call stores it on its own. It gives the time of
    # a burst, or of the whole transmission, and says nothing about which call it was.
    loose = [one for _, one in group if one.window or one.burst]
    left = [(p, one) for p, one in group if not (one.window or one.burst)]
    calls: list[list[tuple[int, Reading]]] = []
    while left:
        call = [left.pop()]
        for _, one in call:  # it grows, so any number of steps leads to all readings of the call
            call += [item for item in left if _same(one, item[1])]
            left = [item for item in left if not _same(one, item[1])]
        calls.append(call)
    secret = {n for n, call in enumerate(calls) if any(one.encrypted for _, one in call)}
    for mark in loose:
        about = [n for n, call in enumerate(calls) if any(_signalled(mark, o) for _, o in call)]
        if len(about) == 1:  # with two it is not known which one, so neither changes
            secret.add(about[0])
    return {place for n in secret for place, one in calls[n] if not one.encrypted}
