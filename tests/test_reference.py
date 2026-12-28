"""The register that is shipped holds nothing about people, and a lookup only suggests."""

from __future__ import annotations

import csv
from compression import zstd
from datetime import date
from pathlib import Path

import pytest

from airsweeper import packs, reference
from airsweeper.config import Location
from airsweeper.model import Candidate, Certainty, Measurements, Span
from airsweeper.naming import bandplan_evidence
from airsweeper.taxonomy import SignalType, Taxonomy

HEAD = (
    "Frequency (Hz),Station Type,Channel Width (Hz),Antenna ERP,Antenna ERP Unit,Antenna ERP Type,Antenna Height,"
    "Emission Code,Licencee Surname,Licencee First Name,Licencee Company,Product Description,Latitude(Deg),"
    "Longitude(Deg),Licence Number,NGR"
)
ROWS = """\
453000000,T,12500,25,W,E,10,11K0F3E,-,-,Example Taxis Ltd,Business Radio,51.123456,-1.987654,X1,ZZ1
453000000,R,12500,-,-,-,10,11K0F3E,-,-,Example Taxis Ltd,Business Radio,51.123456,-1.987654,X1,ZZ1
453000000,T,12500,14,dBW,E,10,7K60FXE,-,-,Example Council,Business Radio,55.0,-3.0,X2,ZZ2
453000000,T,12500,25,W,E,10,11K0F3E,Surname,First,Example Farm Ltd,Business Radio,52.0,-1.0,X3,ZZ3
453000000,T,12500,25,W,E,10,11K0F3E,-,-,A N Other,Business Radio,52.0,-1.0,X4,ZZ4
453000000,T,12500,25,W,E,10,11K0F3E,-,-,Mr A N Other t/a Example Ltd,Business Radio,52.0,-1.0,X5,ZZ5
9000000000,T,12500,25,W,E,10,11K0F3E,-,-,Example Links Ltd,Fixed Links,52.0,-1.0,X6,ZZ6
"""


@pytest.fixture
def small(tmp_path: Path) -> reference.Register:
    source = tmp_path / "in.csv"
    source.write_text(f"{HEAD}\n{ROWS}", "utf-8")
    assert reference.build(source, tmp_path / "out.zst", date(2026, 1, 2)) == 3
    return reference.Register((tmp_path / "out.zst").read_bytes())


def test_only_organisations_keep_a_name_and_a_place(small: reference.Register) -> None:
    assert small.dated == "2026-01-02"
    rows = [dict(zip(reference.COLUMNS, row, strict=True)) for row in csv.reader(small.lines)]
    assert [(r["organisation"], r["lat"], r["lon"], r["erp_dbw"]) for r in rows] == [
        ("", "", "", "14"),
        ("Example Taxis Ltd", "51.12", "-1.99", "14"),
        ("Example Council", "55.00", "-3.00", "14"),
    ]
    text = "\n".join(small.lines)
    for private in ("Surname", "Other", "Farm", "X1", "ZZ", "51.123"):
        assert private not in text


@pytest.mark.parametrize(
    ("type_id", "location", "first"),
    [
        ("nfm-voice", None, "Example Taxis Ltd"),
        ("dmr", None, "Example Council"),
        (None, Location(55.0, -3.1), "Example Council"),
        (None, Location(51.0, -2.0), "Example Taxis Ltd"),
    ],
)
def test_the_likeliest_user_comes_first(
    small: reference.Register, type_id: str | None, location: Location | None, first: str
) -> None:
    found = small.possible_users(453_001_000, type_id, location)
    assert found[0].name == first
    assert found[-1].name == ""
    assert (found[0].km is None) == (location is None)
    assert small.possible_users(453_012_500, type_id, location) == []


def _invented_register(tmp_path: Path, rows: list[tuple[int, str, str]]) -> reference.Register:
    source, target = tmp_path / "in.csv", tmp_path / "out.zst"
    source.write_text(
        HEAD
        + "\n"
        + "".join(
            f"500000000,T,{width},-,-,-,-,{emission},-,-,{name},Example Licence,-,-,-,-\n"
            for width, emission, name in rows
        ),
        "utf-8",
    )
    assert reference.build(source, target, date(2026, 1, 2)) == len(rows)
    return reference.Register(target.read_bytes())


def test_wide_wtr_licence_covers_its_full_width(tmp_path: Path) -> None:
    wide, narrow = "Example Wide Ltd", "Example Narrow Ltd"
    register = _invented_register(
        tmp_path, [(80_000, "80K0F3E", wide), (12_500, "11K0F3E", narrow)]
    )

    for edge in (499_960_000, 500_040_000):
        assert [user.name for user in register.possible_users(edge)] == [wide], (
            "wide licence missing at its inclusive edge"
        )
    assert register.possible_users(499_959_999) == register.possible_users(500_040_001) == []
    assert [user.name for user in register.possible_users(500_000_000)] == [narrow, wide]
    assert [user.name for user in register.possible_users(500_003_001)] == [wide]


@pytest.mark.parametrize(
    ("type_id", "matching"),
    [
        ("wfm", {"Example Mono Ltd", "Example Stereo Ltd"}),
        ("rds", {"Example Mono Ltd", "Example Stereo Ltd"}),
        ("radio-mic", {"Example Mono Ltd"}),
        ("ssb-voice", {"Example Ssb Ltd"}),
        ("dmr", {"Example Digital Ltd"}),
    ],
)
def test_wtr_voice_emissions(tmp_path: Path, type_id: str, matching: set[str]) -> None:
    register = _invented_register(
        tmp_path,
        [
            (200_000, "180KF3E", "Example Mono Ltd"),
            (200_000, "180KF8EHF", "Example Stereo Ltd"),
            (3_000, "2K70J3E", "Example Ssb Ltd"),
            (12_500, "7K60FXE", "Example Digital Ltd"),
        ],
    )
    users = register.possible_users(500_000_000, type_id)
    assert {user.name for user in users if user.fits} == matching, "wrong emission matches"
    assert {user.name for user in users[: len(matching)]} == matching


@pytest.mark.parametrize(
    ("centre", "width", "expected"),
    [
        # Ofcom IR 2009 and ETSI EN 303 405: 6.25 kHz digital and 12.5 kHz analogue/digital.
        (446_003_125, 3_200, "dpmr"),
        (446_196_875, 3_200, "dpmr"),
        (446_006_250, 9_000, "nfm-voice"),
        (446_193_750, 12_000, "dmr"),
        (446_012_500, 3_200, None),
        # Ofcom IR 2027 Table 3.2: 10 kHz steps from 27.60125 MHz, with some tuning error.
        (27_612_250, 9_000, "nfm-voice"),
        (27_609_500, 9_000, None),
    ],
)
def test_uk_channel_rasters(centre: int, width: int, expected: str | None) -> None:
    types = Taxonomy(
        {
            type_id: SignalType(
                type_id,
                type_id,
                "test",
                "signal",
                "invented shape",
                widths_hz=(nominal - 500, nominal + 500),
                waveform=frozenset({"constant_envelope"}),
            )
            for type_id, nominal in (("nfm-voice", 9_000), ("dmr", 12_000), ("dpmr", 3_200))
        },
        {},
    )
    candidate = Candidate(
        0, centre - width // 2, centre + width // 2, centre, 20, 20, 1, (Span(0, 1),)
    )
    measured = Measurements(width, 1, None, 0, 0, 0, 0, None, 0, frozenset({"constant_envelope"}))
    found, hint = bandplan_evidence(candidate, measured, packs.bandplan("uk"), types)
    assert (found.type if found else None) == expected, "wrong UK channel raster"
    assert hint is None
    if found:
        assert found.certainty is Certainty.LIKELY


def test_a_changed_layout_is_an_error(tmp_path: Path) -> None:
    (tmp_path / "in.csv").write_text("a,b\n1,2\n", "utf-8")
    with pytest.raises(reference.RegisterError, match="layout"):
        reference.build(tmp_path / "in.csv", tmp_path / "out", date(2026, 1, 2))
    assert not (tmp_path / "out").exists()


def test_a_failed_fetch_leaves_the_old_copy(tmp_path: Path) -> None:
    (tmp_path / reference.NAME).write_bytes(b"old")
    with pytest.raises(reference.RegisterError, match="fetched"):
        reference.fetch(tmp_path, (tmp_path / "missing.csv").as_uri())
    assert [p.name for p in tmp_path.iterdir()] == [reference.NAME]
    assert (tmp_path / reference.NAME).read_bytes() == b"old"


def test_the_shipped_register_holds_no_people() -> None:
    packed = (packs.root("uk") / reference.NAME).read_bytes()
    lines = zstd.decompress(packed).decode().splitlines()
    assert lines[1].split(",") == list(reference.COLUMNS)
    rows = list(csv.reader(lines[2:]))
    assert len(rows) > 50_000
    for row in rows:
        name, places = row[9], row[7:9]
        if name:
            assert reference.is_organisation(name)
        else:
            assert places == ["", ""]
        assert all(len(place.partition(".")[2]) <= 2 for place in places)


@pytest.mark.parametrize(
    ("hz", "name"),
    [
        (446_006_250, "PMR446 channel 1"),
        (156_800_000, "Marine channel 16 (calling and distress)"),
        (161_975_000, "AIS 1"),
        (225_648_000, "DAB block 12B"),
        (150_000_000, None),
    ],
)
def test_channels(hz: int, name: str | None) -> None:
    assert packs.channel("uk", hz) == name


def test_allocations() -> None:
    assert reference.allocations("uk", 145_000_000) == ["AMATEUR", "AMATEUR-SATELLITE"]
    assert reference.allocations("generic", 145_000_000) == []
