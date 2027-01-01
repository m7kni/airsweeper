"""Which samples of a channel are encrypted, by cases and against a model that asks for each sample."""

from __future__ import annotations

import random
from dataclasses import replace
from itertools import pairwise
from typing import Any

import pytest

from airsweeper.viewer.media.hidden import CARRIER, Heard, hidden, reach

HZ = 150_000_000
A, B = ("one", "group"), ("two", "group")  # who talks to whom


def call(first: int, stop: int, encrypted: bool = False, **more: Any) -> Heard:
    who = more.pop("who", (None, None))
    return Heard(0, more.pop("hz", HZ), first, stop, encrypted, more.get("slot"), *who)


def secret(first: int, stop: int, **more: Any) -> Heard:
    return call(first, stop, True, **more)


CASES = {
    "nothing": ([], []),
    "only clear": ([call(10, 20)], []),
    "clear before": ([call(0, 10), secret(20, 30)], [(20, 30)]),
    "clear after": ([secret(20, 30), call(40, 50)], [(20, 30)]),
    "touching": ([call(10, 20), secret(20, 30), call(30, 40)], [(20, 30)]),
    "inside, on the same carrier": ([secret(10, 40), call(20, 30)], [(10, 40)]),
    "inside, in the other slot": (
        [secret(10, 40, slot="1"), call(20, 30, slot="2")],
        [(10, 20), (30, 40)],
    ),
    "overlapping its start": ([secret(10, 40, slot="1"), call(0, 20, slot="2")], [(20, 40)]),
    "overlapping its end": ([secret(10, 40, slot="1"), call(30, 50, slot="2")], [(10, 30)]),
    "nested in a clear one": ([secret(20, 30, slot="1"), call(10, 40, slot="2")], []),
    "nested, slot not known": ([secret(20, 30), call(10, 40, slot="2")], [(20, 30)]),
    "nested, same slot": ([secret(20, 30, slot="2"), call(10, 40, slot="2")], [(20, 30)]),
    "opposite slots are not the same call": (
        [secret(10, 20, slot="1", who=A), call(10, 20, slot="2", who=A)],
        [],
    ),
    "opposite slots with a longer clear one": (
        [secret(10, 20, slot="1", who=A), call(5, 30, slot="2", who=A)],
        [],
    ),
    "both ways, in two steps": (
        [
            secret(10, 20, who=A, hz=HZ + 2 * CARRIER),
            call(15, 30, who=A, hz=HZ + CARRIER),
            call(25, 40, who=A),
        ],
        [(15, 40)],
    ),
    "the same people later": ([secret(10, 20, who=A), call(30, 40, who=A)], [(10, 20)]),
    "other people in the other slot": (
        [secret(10, 20, slot="1", who=A), call(10, 20, slot="2", who=B)],
        [],
    ),
    "encrypted between two clear": (
        [call(0, 10), secret(20, 30), call(40, 50)],
        [(20, 30)],
    ),
    "a gap between two clear": (
        [call(0, 20, slot="2"), secret(10, 40, slot="1"), call(30, 50, slot="2")],
        [(20, 30)],
    ),
    "two encrypted, one covered": (
        [secret(10, 30, slot="1"), secret(20, 40, slot="2"), call(10, 40, slot="2", who=B)],
        [(20, 40)],
    ),
    "bounded unknown length": ([secret(10, 3010), call(5, 8)], [(10, 3010)]),
    "another tuning": ([secret(10, 20, hz=HZ + CARRIER)], [(10, 20)]),
    "another carrier": ([secret(10, 20, hz=HZ + CARRIER + 1)], []),
}


@pytest.mark.parametrize("name", CASES)
def test_cases(name: str) -> None:
    items, ranges = CASES[name]
    for order in (items, items[::-1]):
        assert hidden(order, HZ)[0] == ranges


def test_how_long_an_item_can_be() -> None:
    assert reach(100, 0.5, 1000, True, "dmr", "") == (100, 600)
    assert reach(100, 0.0001, 1000, True, "dmr", "") == (100, 101)
    assert reach(100, 0.0011, 1000, True, "dmr", "") == (100, 102)  # a part of a sample counts
    for length in (None, 0.0):
        assert reach(100, length, 1000, True, "dmr", "") == (100, 3100)
        assert reach(100, length, 1000, False, "example", "") == (100, 3100)
        assert reach(100, length, 1000, False, "dmr", "CSBK") == (85, 160)
        assert reach(100, length, 1000, False, "dmr", "a frame of next year") == (85, 7780)


def model(items: list[Heard], length: int) -> tuple[list[bool], set[int]]:
    """Ask for each sample whether an encrypted item is on the air there without a clear one beside it."""
    known = {one.id for one in items if one.encrypted}
    for _ in items:
        for one in items:
            for other in items:
                together = any(
                    one.first <= n < one.stop and other.first <= n < other.stop
                    for n in range(length)
                )
                if (
                    one.id in known
                    and together
                    and one.source
                    and one.target
                    and one.source != one.target
                    and (one.source, one.target) == (other.source, other.target)
                    and abs(one.freq_hz - other.freq_hz) <= 12_500
                    and (one.slot is None or other.slot is None or one.slot == other.slot)
                ):
                    known.add(other.id)
    found = []
    for n in range(length):
        here = [
            one for one in items if one.first <= n < one.stop and abs(one.freq_hz - HZ) <= 6_250
        ]
        found.append(
            any(
                one.id in known
                and not any(
                    other.id not in known
                    and (
                        abs(one.freq_hz - other.freq_hz) > 6_250
                        or {one.slot, other.slot} == {"1", "2"}
                    )
                    for other in here
                )
                for one in here
            )
        )
    return found, known


def test_against_a_model_of_single_samples() -> None:
    chance = random.Random(341)
    seen = {True: 0, False: 0}
    for _ in range(1500):
        items = []
        for number in range(chance.randint(1, 7)):
            first = chance.randrange(28)
            one = call(
                first,
                chance.randint(first + 1, 30),
                chance.random() < 0.4,
                hz=HZ + chance.choice((0, 0, 0, 2_500, -6_250, 6_250, 6_251, 12_500)),
                slot=chance.choice((None, "1", "2")),
                who=chance.choice(((None, None), A, B, ("one", None), ("one", "one"))),
            )
            items.append(replace(one, id=number))
        ranges, known = hidden(items, HZ)
        wanted, wanted_known = model(items, 30)
        assert [any(a <= n < b for a, b in ranges) for n in range(30)] == wanted, items
        assert known == wanted_known, items
        assert all(a[1] < b[0] for a, b in pairwise(ranges))
        for one in wanted:
            seen[one] += 1
    assert min(seen.values()) > 5000  # both answers were tried
