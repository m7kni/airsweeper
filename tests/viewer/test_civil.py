"""Hour edges for the viewer's built-in clocks, without opening a database."""

from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from zoneinfo import ZoneInfo

import pytest

from airsweeper.viewer.civil import hours


@pytest.mark.parametrize(
    ("day", "start", "repeated"),
    [
        ("2025-10-26", datetime(2025, 10, 25, 23, tzinfo=UTC), [1, 1]),
        ("2026-03-29", datetime(2026, 3, 29, tzinfo=UTC), []),
    ],
)
def test_hour_edges(day: str, start: datetime, repeated: list[int]) -> None:
    london, utc = ZoneInfo("Europe/London"), ZoneInfo("UTC")
    chosen = date.fromisoformat(day)
    edges = hours(chosen, london)
    assert edges[0] == start
    assert all(hi - lo == timedelta(hours=1) for lo, hi in pairwise(edges))
    assert [edge.astimezone(london).hour for edge in edges[:-1]] == [0, *repeated, *range(2, 24)]
    assert edges[-1].astimezone(london).date() == chosen + timedelta(days=1)
    assert len(hours(chosen, utc)) == 25
