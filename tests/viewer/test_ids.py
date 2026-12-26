"""Public identifiers."""

from __future__ import annotations

import pytest

from airsweeper.viewer import ids
from airsweeper.viewer.errors import Problem


@pytest.mark.parametrize(
    ("identity", "text"),
    [
        (ids.Identity("invented-radio", "12"), "invented-radio::12"),
        (ids.Identity("invented-radio", "12", "7"), "invented-radio:7:12"),
        (ids.Identity("callsign", "A/B:C%3A d"), "callsign::A%2FB%3AC%253A%20d"),
    ],
)
def test_an_identity_survives_a_round_trip(identity: ids.Identity, text: str) -> None:
    assert str(identity) == text
    assert ids.Identity.parse(text) == identity


@pytest.mark.parametrize(
    ("read", "text"),
    [
        (ids.Identity.parse, "radio:12"),
        (ids.Identity.parse, ":7:12"),
        (ids.Identity.parse, "radio:7:"),
        (ids.item, "12"),
        (ids.item, "A" * 64),
        (ids.item, "a" * 32 + "\n"),
        (ids.recording, "12"),
    ],
)
def test_bad_identifiers_are_refused(read, text: str) -> None:
    with pytest.raises(Problem):
        read(text)


def test_keys_are_accepted() -> None:
    assert ids.item("a" * 64) == "a" * 64
    assert ids.recording("b" * 32).hex == "b" * 32
