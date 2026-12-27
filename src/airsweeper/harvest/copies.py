"""Which readings are of an encrypted call. The only place that decides it.

The harvest reads one signal at several tunings, and the encryption flag is not decoded at each of
them. Readings of one call are found by what one radio can do: a radio sends to one target, in one
slot of one carrier, once at a time. If one reading of a call is encrypted, they all are.

A call without both parties cannot be told from another one, so it keeps its own state.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime

# Half of the narrowest channel step, 6.25 kHz. Two readings closer than this are of one carrier.
CARRIER = 3125
# Estimated times let one call run into the next of the same radio. A real copy shares more.
SHARE = 0.5
EDGE = 0.002  # seconds. Two parts of a call that was cut meet within this
MARGIN = 0.12  # seconds. How far the DMR reader lets a checked burst lie from its call
UNKNOWN = frozenset({"", "0", "none", "unknown"})


@dataclass(frozen=True, slots=True)
class Reading:
    encrypted: bool
    protocol: str
    freq_hz: int
    start: float  # seconds from the start of the recording
    seconds: float
    slot: int | None
    source: str
    target: str
    basis: str | None = None  # the reader's "time_basis"
    lead: float = 0  # seconds from the start of its transmission to "start"

    @property
    def stop(self) -> float:
        return self.start + self.seconds


def reading(row: dict, rate: int) -> Reading:
    """A row of the harvest, before it is stored."""
    onset = row.get("onset_utc")
    lead = datetime.fromisoformat(row["utc"]) - datetime.fromisoformat(onset) if onset else None
    return Reading(
        bool(row.get("encrypted")),
        row["mode"],
        row["frequency_hz"],
        row["sample_offset"] / rate,
        row.get("seconds") or 0,
        row.get("slot") or None,
        str(row.get("source") or ""),
        str(row.get("destination") or ""),
        row.get("time_basis"),
        lead.total_seconds() if lead else 0,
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
    shared = min(a.stop, b.stop) - second.start
    if shared > 0 and shared >= SHARE * min(a.seconds, b.seconds):
        return True
    # The harvest cuts a long call at a fixed time, and can find the flag on one side only. The
    # transmission of the later part had then begun before the cut.
    return (
        a.freq_hz == b.freq_hz
        and abs(second.start - first.stop) < EDGE
        and second.basis == "onset"
        and second.lead > EDGE
    )


def _signalled(mark: Reading, call: Reading) -> bool:
    """Whether an indication that is not tied to a call can be about this one."""
    if not _carrier(mark, call):
        return False
    if mark.basis == "link":  # one burst, such as the header before the speech
        return call.start - MARGIN <= mark.start <= call.stop + MARGIN
    return _same(mark, call)


def twins(readings: Iterable[Reading]) -> set[int]:
    """The places of the readings that are stored as clear, and are of an encrypted call."""
    known: dict[tuple[str, str, str], list[tuple[int, Reading]]] = defaultdict(list)
    for place, one in enumerate(readings):
        if one.source.lower() not in UNKNOWN and one.target.lower() not in UNKNOWN:
            known[one.protocol, one.source, one.target].append((place, one))
    found: set[int] = set()
    for group in known.values():
        if any(one.encrypted for _, one in group) and not all(one.encrypted for _, one in group):
            found |= _twins(group)
    return found


def _twins(group: Sequence[tuple[int, Reading]]) -> set[int]:
    # A reader that cannot tie an indication to one call stores it on its own. It gives the time of
    # a burst, or of the whole transmission, and says nothing about which call it was.
    loose = [one for _, one in group if one.encrypted and one.basis in ("range", "link")]
    left = [(p, one) for p, one in group if not (one.encrypted and one.basis in ("range", "link"))]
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
