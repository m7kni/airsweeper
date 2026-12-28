"""Steady neighbours through the survey and full naming path, on generated signals."""

import pytest

from airsweeper.model import Certainty
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement
from airsweeper.trial import analyse


@pytest.mark.parametrize(
    ("kind", "rate", "centre", "upper_db"),
    [
        ("dpmr", 6_000_000, 446_000_000, 18),
        ("nxdn", 6_000_000, 447_000_000, 18),
        ("dpmr", 6_000_000, 446_000_700, 12),
        ("nxdn", 6_000_000, 446_000_350, 24),
        ("dpmr", 2_400_000, 446_000_000, 18),
        ("nxdn", 3_000_000, 446_000_000, 18),
        ("dpmr", 7_000_000, 446_000_000, 18),
        ("nxdn", 10_000_000, 446_000_000, 18),
    ],
)
def test_steady_neighbours(kind: str, rate: int, centre: int, upper_db: int) -> None:
    signal = generators()[kind]
    pair = [Placement(signal, 446_200_000, 18), Placement(signal, 446_212_500, upper_db)]
    found = analyse(pair, centre, 1.0, rate_hz=rate)
    assert [o.named.type for o in found] == [kind, kind]
    assert all(o.named.certainty >= Certainty.MEASURED for o in found)
    assert [o.candidate.centre_hz for o in found] == pytest.approx(
        [446_200_000, 446_212_500], abs=1000
    )


@pytest.mark.parametrize("rate", [2_400_000, 6_000_000])
def test_one_wider_channel_stays_whole(rate: int) -> None:
    placed = [Placement(generators()["ysf"], 446_200_000, 18)]
    found = analyse(placed, 446_000_000, 1.0, rate_hz=rate)
    assert [o.named.type for o in found] == ["ysf"]
    assert found[0].candidate.width_hz > 8000
