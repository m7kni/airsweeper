"""Search language contracts, using only invented examples."""

from datetime import UTC, datetime

import pytest

from airsweeper.viewer.errors import Problem
from airsweeper.viewer.query import Filter, parse


def test_untagged_query_keeps_other_scope() -> None:
    given, read = parse("kind:message -has:tag -id:EX-101 -field.header.length>=20")
    assert given.json() == {
        "kinds": ["message"],
        "exclude_has": ["tag"],
        "exclude_identities": [{"value": "EX-101"}],
        "exclude_fields": [{"name": "header.length", "value": 20, "op": ">="}],
    }
    assert Filter.read(given.json()) == given
    assert all(part["says"].startswith("Not ") for part in read[1:])


def test_or_branches_with_implicit_and_and_quotes() -> None:
    given, read = parse('type:example (text:"blue OR green" OR text:red) check:passed')
    assert given.json() == {
        "any_of": [
            {
                "types": ["example"],
                "checks": ["passed"],
                "words": [{"place": "text", "text": "blue OR green"}],
            },
            {
                "types": ["example"],
                "checks": ["passed"],
                "words": [{"place": "text", "text": "red"}],
            },
        ],
    }
    assert [one["text"] for one in read] == [
        "type:example",
        'text:"blue OR green"',
        "text:red",
        "check:passed",
    ]
    assert Filter.read(given.json()).join(Filter(kinds=("message",))).json() == {
        "kinds": ["message"],
        **given.json(),
    }


@pytest.mark.parametrize("query", ["OR example", "example OR", "example OR (other", "one OR ()"])
def test_incomplete_or(query: str) -> None:
    with pytest.raises(Problem) as caught:
        parse(query)
    error = caught.value.body["error"]
    assert error["code"] == "bad_query"
    start, end = error["at"]
    assert 0 <= start < end <= len(query)


def test_expanding_or_cannot_multiply_unboundedly() -> None:
    with pytest.raises(Problem, match="alternatives"):
        parse("(a OR b) (c OR d) (e OR f) (g OR h)")


@pytest.mark.parametrize(
    "text, start, end",
    [
        ("on:today", "2025-03-30T00:00:00.000000Z", "2025-03-30T23:00:00.000000Z"),
        ("on:yesterday", "2025-03-29T00:00:00.000000Z", "2025-03-30T00:00:00.000000Z"),
        ("from:-24h", "2025-03-29T12:00:00.000000Z", None),
        ("last:7d", "2025-03-23T12:00:00.000000Z", "2025-03-30T12:00:00.000000Z"),
    ],
)
def test_relative_dates_use_local_days_or_elapsed_time(
    text: str, start: str, end: str | None
) -> None:
    given, _ = parse(text, "Europe/London")
    saved = Filter.read(given.json())
    applied = saved.at(datetime(2025, 3, 30, 12, tzinfo=UTC)).json()
    assert applied == {"from": start, **({"to": end} if end else {})}
