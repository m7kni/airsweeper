"""Exercise slice coverage through planning, generated IQ and the CLI."""

import json
from contextlib import closing
from dataclasses import replace
from itertools import pairwise
from pathlib import Path

import numpy as np
import pytest

from airsweeper.catalogue import Catalogue
from airsweeper.cli import main
from airsweeper.config import ConfigError, PassPlan, Radio
from airsweeper.examine import Examiner
from airsweeper.plan import needs, slices
from airsweeper.sigmf import Reader
from airsweeper.sources.base import RadioInfo
from airsweeper.storage import Folder
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement, mix, write_scene

RADIO = Radio("test", "synthetic", gain=0)
INFO = RadioInfo("synthetic", 24_000_000, 1_766_000_000, (10_000_000,), 0.8, (0,), "ci16_le")


@pytest.mark.parametrize(
    ("rate", "share"),
    [(10_000_000, 0.8), (6_000_000, 0.8), (2_400_000, 0.83), (2_000_000, 0.8), (1_750_000, 0.8)],
)
def test_aviation_pass_covers_every_requested_channel(rate: int, share: float) -> None:
    radios = [(replace(RADIO, rate_hz=rate), replace(INFO, usable=share))]
    for start, stop in ((24, 1216), (959.95, 1215.01), (960.15, 1216), (977.99, 1090.01)):
        plan = PassPlan("air", ((start, stop),), aviation=True)
        made = slices(plan, radios)
        assert made == slices(plan, radios)
        assert len({s.centre_hz for s in made}) == len(made)
        edges = sorted(
            (s.centre_hz - s.usable_hz // 2, s.centre_hz + s.usable_hz // 2) for s in made
        )
        assert edges[0][0] <= start * 1e6 and edges[-1][1] >= stop * 1e6
        assert all(left[1] - right[0] >= 100_000 for left, right in pairwise(edges))
        for mhz, margin in [(978, 600_000), (1090, 700_000)] + [
            (f, 200_000) for f in range(960, 1216) if start <= f < stop
        ]:
            hz = mhz * 1_000_000
            assert any(a <= hz - margin and hz + margin <= b for a, b in edges), (start, mhz)


def test_dme_boundary_moves_only_on_request_and_saves_a_recording() -> None:
    radios = [(replace(RADIO, rate_hz=2_000_000), INFO)]
    plan = PassPlan("aviation", ((1000.5, 1003.35),))
    warnings: list[str] = []
    ordinary = slices(plan, radios, warn=warnings.append)
    assert [s.centre_hz for s in ordinary] == [1_001_300_000, 1_002_675_000]
    assert len(warnings) == 1 and "1 DME channel" in warnings[0] and "1002" in warnings[0]
    warnings.clear()
    first, second = slices(replace(plan, aviation=True), radios, warn=warnings.append)
    assert second.centre_hz - first.centre_hz <= 1_500_000
    assert second.centre_hz - 800_000 <= 1_001_800_000
    assert second.centre_hz + 800_000 >= 1_003_350_000
    assert not warnings


def test_dme_coverage_on_the_first_radio_does_not_add_to_cost() -> None:
    second = replace(RADIO, label="second", rate_hz=3_000_000, low_hz=1_000_000_000)
    radios = [(RADIO, INFO), (second, INFO)]
    plan = PassPlan("air", ((999.8, 1006),), seconds=65, visits=2, gain=12, aviation=True)
    (item,) = slices(plan, radios)
    assert (item.radio, item.centre_hz, item.gain) == ("test", 1_002_900_000, 12)
    total = needs([plan], radios)
    assert (total.slices, total.recordings) == (1, 4)
    assert total.hours == pytest.approx(2 * (65 + 3) / 3600)
    assert total == needs([replace(plan, aviation=False)], radios)


def test_dme_exact_fit_and_narrow_radio_count_only_requested_channels() -> None:
    plan = PassPlan("air", ((959.8, 961), (1214.9, 1216.1)), aviation=True)
    warnings: list[str] = []
    narrow = replace(RADIO, label="narrow", rate_hz=499_999)
    exact = replace(RADIO, rate_hz=500_000)
    made = slices(plan, [(narrow, INFO), (exact, INFO)], warn=warnings.append)
    assert {960_000_000, 1_215_000_000} <= {s.centre_hz for s in made if s.radio == "test"}
    assert not warnings
    slices(plan, [(narrow, INFO)], warn=warnings.append)
    assert len(warnings) == 1
    assert "narrow" in warnings[0] and "2 DME channels" in warnings[0] and "400 kHz" in warnings[0]


def test_dme_and_uat_share_a_tuning_only_with_the_full_uat_margin() -> None:
    narrow = replace(RADIO, rate_hz=475_000)
    wide = replace(RADIO, label="wide", rate_hz=3_500_000)
    radios = [(narrow, INFO), (replace(narrow, label="other"), INFO), (wide, INFO)]
    plan = PassPlan("air", ((975.95, 976.02), (977.95, 978.02)), aviation=True)
    made = slices(plan, radios)
    # The sweep cannot fit either channel. With 2.8 MHz usable, only 977.2 includes both edges.
    assert [s.centre_hz for s in made if s.radio == "wide"] == [977_200_000]
    assert needs([plan], radios).recordings == len(made) == 3


def test_dme_overlapping_ranges_share_a_resume_key() -> None:
    plan = PassPlan("air", ((1002.99, 1003.01), (1003, 1003.02)), aviation=True)
    made = slices(plan, [(replace(RADIO, rate_hz=500_000), INFO)])
    assert [s.centre_hz for s in made] == [1_003_000_000]
    with pytest.raises(ConfigError, match="1 DME channel"):
        slices(plan, [(replace(RADIO, rate_hz=250_000), INFO)])


def test_record_reuses_an_old_pass_only_when_aviation_is_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AIRSWEEPER_FOUND", raising=False)
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    config = tmp_path / "config.toml"
    settings = """[storage]
reserve_gb = 0
[[radio]]
label = "test"
driver = "synthetic"
rate_hz = 1_000_000
gain = 0
[[pass]]
name = "air"
ranges_mhz = [[1003, 1003.55]]
seconds = 0.05
"""
    folder = Folder(tmp_path)
    folder.make()
    old = {
        "name": "air",
        "ranges_mhz": [[1003.0, 1003.55]],
        "seconds": 0.05,
        "visits": 1,
        "gain": "",
    }
    with closing(Catalogue(folder.catalogue)) as catalogue:
        previous = catalogue.open_pass(
            "air", json.dumps({"pass": old, "slices": 1}, sort_keys=True)
        )
        # Both passes cost one slice. Only the setting distinguishes them at restart.
        config.write_text(settings + "aviation = true\n")
        assert main(["record", "--data", str(tmp_path)]) == 0
        (aviation,) = catalogue.rows("SELECT pass, centre_hz FROM recording")
        assert aviation["pass"] != previous
        assert abs(aviation["centre_hz"] - 1_003_000_000) <= 215_000
        config.write_text(settings)
        assert main(["record", "--data", str(tmp_path)]) == 0
        assert catalogue.recorded(previous) == {("test", 1_003_275_000, 0, 0)}
        assert all(row["finished"] for row in catalogue.rows("SELECT finished FROM pass"))


@pytest.mark.parametrize("rate", [10_000_000, 6_000_000, 2_400_000, 2_000_000, 1_750_000])
def test_each_radio_gets_the_whole_channel(rate: int) -> None:
    radios = [(replace(RADIO, rate_hz=rate), INFO)]
    for start in (24, 960.15, 977.99):
        plan = PassPlan("test", ((start, 1216),), seconds=1, visits=2)
        made = slices(plan, radios)
        assert made == slices(plan, radios)
        assert len({s.centre_hz for s in made}) == len(made)
        assert needs([plan], radios).recordings == 2 * len(made)
        for hz, margin in ((978_000_000, 600_000), (1_090_000_000, 700_000)):
            assert any(abs(s.centre_hz - hz) + margin <= s.usable_hz / 2 for s in made), (start, hz)


def test_supplement_on_one_radio_that_can_tune_it() -> None:
    radios = [
        (replace(RADIO, rate_hz=1_000_000), INFO),
        (replace(RADIO, label="restricted", high_hz=1_089_000_000), INFO),
        (replace(RADIO, label="second"), INFO),
        (replace(RADIO, label="third"), INFO),
    ]
    plan = PassPlan("test", ((1089.9, 1090.1),))
    assert [(s.radio, s.centre_hz) for s in slices(plan, radios)] == [
        ("test", 1_090_000_000),
        ("second", 1_090_000_000),
    ]


@pytest.mark.parametrize(("of_pass", "expected"), [("", 28.0), (12.0, 12.0), ("auto", "auto")])
def test_the_extra_slices_use_the_gain_of_the_pass_or_radio(
    of_pass: str | float, expected: str | float
) -> None:
    plan = PassPlan("test", ((24, 1216),), gain=of_pass)
    made = slices(plan, [(replace(RADIO, gain=28.0), INFO)])
    assert made[-1].centre_hz == 1_090_000_000
    assert {s.gain for s in made} == {expected}


@pytest.mark.parametrize(
    ("kind", "detector", "mhz", "rate"),
    [
        ("ads-b", "modes", 1090, 1_750_000),
        ("uat", "uat", 978, 1_500_000),
        ("dme", "dme", 1003, 500_000),
    ],
)
def test_a_channel_that_just_fits_is_examined(
    tmp_path: Path, kind: str, detector: str, mhz: int, rate: int
) -> None:
    plan = PassPlan("test", ((mhz - 0.1, mhz + 0.1),))
    (item,) = slices(plan, [(replace(RADIO, rate_hz=rate), INFO)])
    signal = Placement(generators()[kind], mhz * 1_000_000, 20)
    iq = mix([signal], item.centre_hz, rate, 1, np.random.default_rng(1))
    meta = write_scene(tmp_path, "air", iq, item.centre_hz, rate, item.usable_hz)
    with Reader(tmp_path, meta) as reader:
        result = Examiner(reader, only=[detector]).run()
    assert any(o.named.type == kind for o in result.observations)


def test_plan_warns_about_only_requested_channels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("AIRSWEEPER_FOUND", raising=False)
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    (tmp_path / "config.toml").write_text("""[storage]
reserve_gb = 0
[[radio]]
label = "narrow"
driver = "synthetic"
rate_hz = 1_000_000
[[pass]]
name = "air"
ranges_mhz = [[1003, 1003.7], [1089.6, 1090.6]]
""")
    assert main(["plan", "--data", str(tmp_path)]) == 0
    output = capsys.readouterr().out
    assert "Mode S" in output and "1090" in output and "narrow" in output
    assert "DME" in output and "1003" in output
    assert "UAT" not in output
