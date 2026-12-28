"""Catalogue visits without a wide name beside a recognised wide signal."""

from pathlib import Path

import pytest

from airsweeper.catalogue import Catalogue
from tests.test_catalogue import analysed, heard, recording

HZ = 222_064_000
WIDTH = 1_536_000


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("kind", [None, "repeating", "ofdm"])
def test_wide_visit_rejoins_dab(tmp_path: Path, kind: str | None, reverse: bool) -> None:
    catalogue = Catalogue(tmp_path / "catalogue.db")
    try:
        names = ["dab", kind]
        if reverse:
            names.reverse()
        for number, name in enumerate(names):
            catalogue.store(recording(catalogue, number, HZ), analysed(heard(HZ, name, WIDTH)))
        rows = catalogue.rows("SELECT centre_hz, width_hz, type, visits FROM signal")
        assert [tuple(row) for row in rows] == [(HZ, WIDTH, "dab", 2)]
    finally:
        catalogue.close()


@pytest.mark.parametrize("reverse", [False, True])
def test_wide_visit_keeps_neighbours_and_combs(tmp_path: Path, reverse: bool) -> None:
    catalogue = Catalogue(tmp_path / "catalogue.db")
    try:
        adjacent = HZ + 1_600_000
        teeth = (HZ - WIDTH // 2, HZ, HZ + WIDTH // 2)
        items = [
            heard(HZ, "dab", WIDTH),
            heard(HZ - 80_000, None, 1_500_000),
            heard(HZ, None, 8000),
            heard(HZ, "comb-steady", WIDTH, teeth=teeth),
            heard(HZ, "comb-pulsed", WIDTH, teeth=teeth[::2]),
            heard(adjacent, "dab", WIDTH),
            heard(adjacent, "repeating", WIDTH),
        ]
        if reverse:
            items.reverse()
        for number, item in enumerate(items):
            catalogue.store(recording(catalogue, number, item.candidate.centre_hz), analysed(item))
        rows = catalogue.rows(
            "SELECT centre_hz, width_hz, type, visits FROM signal ORDER BY centre_hz, width_hz, type"
        )
        assert [tuple(row) for row in rows] == [
            (HZ - 31_000, 1_598_000, "dab", 2),
            (HZ, 8000, None, 1),
            (HZ, WIDTH, "comb-pulsed", 1),
            (HZ, WIDTH, "comb-steady", 1),
            (adjacent, WIDTH, "dab", 2),
        ]
    finally:
        catalogue.close()
