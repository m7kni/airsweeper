"""Search language contracts, using only invented examples."""

from datetime import UTC, datetime

import pytest

from airsweeper.packs import Band, BandPlan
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
        "types": ["example"],
        "checks": ["passed"],
        "any_of": [
            {"words": [{"place": "text", "text": "blue OR green"}]},
            {"words": [{"place": "text", "text": "red"}]},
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
    span = error["at"]
    assert isinstance(span, list)
    start, end = span
    assert isinstance(start, int) and isinstance(end, int)
    assert 0 <= start < end <= len(query)


def test_expanding_or_cannot_multiply_unboundedly() -> None:
    with pytest.raises(Problem, match="alternatives"):
        parse("(a OR b) (c OR d) (e OR f) (g OR h)")
    with pytest.raises(Problem, match="no part called mode"):
        Filter.read({"any_of": [{"mode": "fuzzy", "types": ["example"]}, {"kinds": ["call"]}]})


def test_band_uses_configured_half_open_ranges_without_widening_frequency() -> None:
    plan = BandPlan(
        "example", (Band(100_000, 200_000, "EX-Band"), Band(300_000, 400_000, "EX-Band"))
    )
    given, _ = parse("band:ex-band freq:0.15MHz", reference_plan=plan)
    assert given.json() == {
        "band_ranges": [{"low": 100_000, "high": 200_000}, {"low": 300_000, "high": 400_000}],
        "frequencies": [{"hz": 150_000, "tolerance": 0}],
    }
    with pytest.raises(Problem, match="no band called"):
        parse("band:other", reference_plan=plan)


def test_existing_quotes_and_parenthesised_words_are_not_operators() -> None:
    given, _ = parse('"red OR blue" EX(OR)')
    assert given.json() == {"words": [{"text": "red OR blue"}, {"text": "EX(OR)"}]}


@pytest.mark.parametrize(
    "text", ["last:-2d", "from:-0h", "last:999999999999d", 'field.x>"2"', "field.x>=inf"]
)
def test_bad_new_numbers(text: str) -> None:
    with pytest.raises(Problem) as caught:
        parse(text)
    assert caught.value.body["error"]["at"] == [0, len(text)]


def test_relative_windows_do_not_silently_replace_another() -> None:
    with pytest.raises(Problem, match="given twice"):
        parse("from:-24h last:7d")


def test_negative_false_and_legacy_scope_round_trip() -> None:
    given, _ = parse("-encrypted:no -kind:signals -check:failed -has:clip")
    stable = {"bbox": [-2, -1, 2, 1], "near": [0, 0, 1], "exclude_types": ["example"]}
    saved = given.join(Filter.read(stable)).json()
    assert saved == {
        **stable,
        "exclude_encrypted": False,
        "exclude_kinds": ["signal"],
        "exclude_checks": ["failed"],
        "exclude_has": ["clip"],
    }
    assert Filter.read(saved).json() == saved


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


def test_reading_and_raw_has_filters_round_trip() -> None:
    given, read = parse("reading.temperature_C>=20 has:raw has:readings -reading.pressure:3")
    assert given.json() == {
        "readings": [{"name": "temperature_C", "value": 20, "op": ">="}],
        "has": ["raw", "readings"],
        "exclude_readings": [{"name": "pressure", "value": 3}],
    }
    assert Filter.read(given.json()) == given
    assert [part["says"] for part in read][:3] == [
        "temperature_C >= 20",
        "Has: raw",
        "Has: readings",
    ]
    with pytest.raises(Problem, match="reading value as a number"):
        parse("reading.temperature:hot")
