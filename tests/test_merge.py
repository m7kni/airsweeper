"""Sweep centres across repeated visits and independent receiver clocks."""

from pathlib import Path

import pytest

from airsweeper import merge
from airsweeper.catalogue import Catalogue
from airsweeper.sigmf import Meta
from airsweeper.taxonomy import load
from tests.test_catalogue import analysed, heard, recording

HZ = 400_000_000


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("anchor", ["a", "b"])
@pytest.mark.parametrize("offset", [6000, -6000])
def test_receiver_ties_keep_both_visits_on_the_nearer_channel(
    tmp_path: Path, reverse: bool, anchor: str, offset: int
) -> None:
    catalogue = Catalogue(tmp_path / "catalogue.db")
    try:
        visits = [(anchor, HZ), ("a", HZ + offset), ("b", HZ + offset)]
        if reverse:
            visits.reverse()
        for radio, centre in visits:
            meta = Meta(
                f"{radio}{centre}",
                "ci8",
                2_400_000,
                HZ,
                24_000_000,
                "2026-01-01T00:00:00Z",
                "x",
                radio,
            )
            visit = catalogue.add_recording(meta, 100)
            catalogue.store(visit, analysed(heard(centre, "carrier", 4000)), recompute=False)
        merge.recompute(catalogue.db)
        signals = catalogue.rows("SELECT centre_hz, visits FROM signal ORDER BY centre_hz")
        assert [tuple(row) for row in signals] == sorted([(HZ, 1), (HZ + offset, 2)])
    finally:
        catalogue.close()


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(("other", "offset"), [(0, 6000), (0, -6000), (0, 1000), (500, 6000)])
def test_mixed_names_allow_normal_matching_but_not_clock_slack(
    tmp_path: Path, reverse: bool, other: int, offset: int
) -> None:
    catalogue = Catalogue(tmp_path / "catalogue.db")
    try:
        visits = [
            ("a", HZ, "carrier"),
            ("b", HZ + other, "nfm-voice"),
            ("c", HZ + offset, "carrier"),
        ]
        if reverse:
            visits.reverse()
        for radio, centre, kind in visits:
            meta = Meta(radio, "ci8", 2_400_000, HZ, 24_000_000, "2026-01-01T00:00:00Z", "x", radio)
            visit = catalogue.add_recording(meta, 100)
            catalogue.store(visit, analysed(heard(centre, kind, 4000)), recompute=False)
        merge.recompute(catalogue.db)
        signals = catalogue.rows("SELECT centre_hz, visits FROM signal ORDER BY centre_hz")
        expected = [(HZ, 3)] if offset == 1000 else sorted([(HZ + other // 2, 2), (HZ + offset, 1)])
        assert [tuple(row) for row in signals] == expected
    finally:
        catalogue.close()


def test_sorted_visits_keep_the_full_medians(tmp_path: Path) -> None:
    catalogue = Catalogue(tmp_path / "catalogue.db")
    try:
        for i in range(100):
            start = f"2026-01-01T00:{i // 60:02}:{i % 60:02}Z"
            visit = catalogue.add_recording(
                Meta(str(i), "ci8", 2_400_000, HZ, 24_000_000, start, "x"), 100
            )
            item = heard(HZ - 990 + 20 * i, width=8000 + 2 * i)
            catalogue.store(visit, analysed(item), recompute=False)
        merge.recompute(catalogue.db)
        signals = catalogue.rows("SELECT centre_hz, width_hz, visits FROM signal")
        assert [tuple(row) for row in signals] == [(HZ, 8099, 100)]
    finally:
        catalogue.close()


def test_centres_cannot_walk_to_the_next_channel(tmp_path: Path) -> None:
    catalogue = Catalogue(tmp_path / "catalogue.db")
    try:
        # Each successive step has enough repeats to move even a full median.
        items = [heard(HZ + step * 1400, width=4000) for step in range(5) for _ in range(2**step)]
        catalogue.store(recording(catalogue, 1, HZ), analysed(*items), recompute=False)
        rows = catalogue.rows(
            "SELECT o.*, r.start FROM observation o JOIN recording r ON r.id = o.recording"
        )
        groups = merge.cluster(rows, load())
        assert groups[0].observations[0]["centre_hz"] == HZ
        assert groups[-1].observations[-1]["centre_hz"] == HZ + 5600
        for group in groups:
            centres = [row["centre_hz"] for row in group.observations]
            assert max(centres) - min(centres) <= 3000
    finally:
        catalogue.close()


@pytest.mark.parametrize(
    ("hz", "offset", "second_radio", "second_type", "join"),
    [
        (HZ, 6000, "second", "carrier", True),  # 15 ppm
        (HZ, -6000, "second", "carrier", True),
        (2 * HZ, 12000, "second", "carrier", True),
        (HZ, 6000, "first", "carrier", False),
        (HZ, 6250, "second", "carrier", False),
        (HZ, 6000, "second", "nfm-voice", False),
    ],
)
def test_receiver_offsets(
    tmp_path: Path, hz: int, offset: int, second_radio: str, second_type: str, join: bool
) -> None:
    catalogue = Catalogue(tmp_path / "catalogue.db")
    try:
        for radio, shift, kind in [("first", 0, "carrier"), (second_radio, offset, second_type)]:
            meta = Meta(
                str(shift), "ci8", 2_400_000, hz, 24_000_000, "2026-01-01T00:00:00Z", "x", radio
            )
            visit = catalogue.add_recording(meta, 100)
            items = [heard(hz + shift + delta, kind, 4000) for delta in (0, 25_000)]
            catalogue.store(visit, analysed(*items))
        signals = catalogue.rows("SELECT centre_hz, visits FROM signal ORDER BY centre_hz")
        expected = (
            [(hz + offset // 2 + delta, 2) for delta in (0, 25_000)]
            if join
            else sorted((hz + shift + delta, 1) for shift in (0, offset) for delta in (0, 25_000))
        )
        assert [tuple(row) for row in signals] == expected
    finally:
        catalogue.close()
