"""Exercise multi-radio ownership and range union through the sweep planner."""

from dataclasses import replace

import pytest

from airsweeper.config import PassPlan, Radio
from airsweeper.plan import needs, slices
from airsweeper.sources.base import RadioInfo

INFO = RadioInfo("synthetic", 20_000_000, 1_200_000_000, (2_000_000,), 1.0, (0,), "ci16_le")
FIRST = Radio("first", "synthetic", gain=0)
SECOND = Radio("second", "synthetic", rate_hz=3_000_000, gain=0)


@pytest.mark.parametrize("aviation", [False, True])
def test_plan_uses_aviation_coverage_from_any_radio(aviation: bool) -> None:
    plan = PassPlan(
        "shared", ((977.9, 978.1), (1002.9, 1003.1), (1089.9, 1090.1)), aviation=aviation
    )
    made = slices(plan, [(FIRST, INFO), (SECOND, INFO)])
    assert [(s.radio, s.centre_hz, s.rate_hz) for s in made] == [
        ("first", 978_000_000, 2_000_000),
        ("second", 1_003_000_000, 3_000_000),
        ("first", 1_090_000_000, 2_000_000),
    ], "aviation coverage already exists on a planned slice"


@pytest.mark.parametrize("aviation", [False, True])
def test_plan_adds_one_uat_slice_at_a_sufficient_rate(aviation: bool) -> None:
    # The first slice is wide enough but its sample rate cannot support the UAT filter.
    slow = replace(FIRST, rate_hz=1_400_000)
    third = replace(FIRST, label="third")
    warnings: list[str] = []
    plan = PassPlan("uat", ((977.9, 978.1),), aviation=aviation)
    made = slices(plan, [(slow, INFO), (SECOND, INFO), (third, INFO)], warn=warnings.append)
    assert [(s.radio, s.centre_hz, s.rate_hz) for s in made] == [
        ("first", 978_000_000, 1_400_000),
        ("second", 978_000_000, 3_000_000),
    ], "the missing UAT channel needs only one capable radio"
    assert not warnings


def test_plan_assigns_missing_dme_to_radios_that_can_reach_the_channels() -> None:
    narrow = replace(FIRST, rate_hz=380_000)
    lower = replace(SECOND, rate_hz=400_000, low_hz=1_003_000_000, high_hz=1_004_000_000)
    upper = replace(SECOND, label="upper", rate_hz=600_000, low_hz=1_003_000_000)
    plan = PassPlan("dme", ((1002.9, 1003.05), (1003.9, 1004.05)), aviation=True)
    warnings: list[str] = []
    made = slices(plan, [(narrow, INFO), (lower, INFO), (upper, INFO)], warn=warnings.append)
    # Each channel needs 200 kHz on both sides in one recording.
    assert [
        [
            (s.radio, s.centre_hz)
            for s in made
            if abs(s.centre_hz - hz) + 200_000 <= s.usable_hz // 2
        ]
        for hz in (1_003_000_000, 1_004_000_000)
    ] == [
        [("second", 1_003_000_000)],
        [("upper", 1_004_000_000)],
    ], "the DME channel at 1003 MHz must not be added on both radios"
    assert not warnings


@pytest.mark.parametrize("aviation", [False, True])
def test_plan_unions_overlapping_ranges_without_losing_visits(aviation: bool) -> None:
    radios = [(FIRST, INFO), (replace(SECOND, low_hz=42_000_000, high_hz=46_000_000), INFO)]
    plan = PassPlan(
        "ranges",
        ((43, 45), (50, 51), (40, 43.5), (41, 41.5), (45.1, 46), (45.25, 45.5)),
        seconds=65,
        visits=2,
        aviation=aviation,
    )
    canonical = replace(plan, ranges_mhz=((40, 45), (45.1, 46), (50, 51)))
    made = slices(plan, radios)
    assert made == slices(canonical, radios), "intersecting ranges must be swept as one range"
    assert needs([plan], radios).recordings == len(made) * 4  # two visits, two parts each
