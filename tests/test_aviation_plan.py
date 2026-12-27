"""Exercise slice coverage through planning, generated IQ and the CLI."""

from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from airsweeper.cli import main
from airsweeper.config import PassPlan, Radio
from airsweeper.examine import Examiner
from airsweeper.plan import needs, slices
from airsweeper.sigmf import Reader
from airsweeper.sources.base import RadioInfo
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement, mix, write_scene

RADIO = Radio("test", "synthetic", gain=0)
INFO = RadioInfo("synthetic", 24_000_000, 1_766_000_000, (10_000_000,), 0.8, (0,), "ci16_le")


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


def test_supplement_only_the_radios_that_need_and_can_tune_it() -> None:
    radios = [
        (RADIO, INFO),
        (replace(RADIO, label="second"), INFO),
        (replace(RADIO, label="restricted", high_hz=1_089_000_000), INFO),
    ]
    plan = PassPlan("test", ((1089, 1091),))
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
