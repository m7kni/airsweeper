"""Invented country packs through the command and the page's lookup functions."""

import urllib.request
from compression import zstd
from pathlib import Path

import pytest

from airsweeper import packs, reference
from airsweeper.cli import main
from airsweeper.config import ConfigError

MANIFEST = 'version = 1\nid = "trial"\nsource = "Invented"\nlicence = "Example"\n'
PLAN = '[[band]]\nlow_hz = 1000\nhigh_hz = 2000\nname = "Outer"\nraster_hz = 50\n'
CHANNELS = (
    '[[group]]\nsource = "Invented"\nslack_hz = 5\nchannels = [[1100, "One"], [1500, "Two"]]\n'
)


@pytest.fixture
def trial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "packs" / "trial"
    folder.mkdir(parents=True)
    monkeypatch.setenv("AIRSWEEPER_PACKS", str(folder.parent))
    (folder / "pack.toml").write_text(MANIFEST)
    (folder / "bandplan.toml").write_text(PLAN)
    (folder / "channels.toml").write_text(CHANNELS)
    return folder


def test_country_pack_cli(trial: Path, capsys: pytest.CaptureFixture[str]) -> None:
    args = ["check-bandplan", "--data", str(trial.parent.parent), "--country", "trial"]
    assert main(args) == 0
    assert "1000 to 2000 Hz: Outer" in capsys.readouterr().out
    assert "trial" in packs.available()
    assert packs.channel("trial", 1105) == "One"
    assert packs.channel("trial", 1106) is None
    assert reference.register("trial", trial.parent) is None
    assert reference.allocations("trial", 1100) == []


def test_country_pack_overlay(trial: Path) -> None:
    local = trial.parent / "local"
    local.mkdir()
    (local / "pack.toml").write_text(MANIFEST.replace("trial", "local") + 'extends = "trial"\n')
    (local / "bandplan.toml").write_text('[[band]]\nlow_hz=1400\nhigh_hz=1600\nname="Inner"')
    (local / "channels.toml").write_text(
        '[[group]]\nsource="Example"\nslack_hz=2\nchannels=[[1500,"Updated"],[1800,"New"]]'
    )
    (trial / "allocations.json").write_text('{"bands":[[1000,2000,"Example",true]]}')
    plan = packs.bandplan("local")
    assert [(b.low_hz, b.high_hz, b.name, b.raster_hz) for b in plan.bands] == [
        (1000, 1400, "Outer", 50),
        (1400, 1600, "Inner", 0),
        (1600, 2000, "Outer", 50),
    ]
    assert packs.channel("local", 1100) == "One"
    assert packs.channel("local", 1500) == "Updated"
    assert packs.channel("local", 1503) is None
    assert packs.channel("local", 1800) == "New"
    assert packs.channel("trial", 1500) == "Two"
    assert reference.allocations("local", 1500) == ["EXAMPLE"]
    assert packs.bandplan("local", trial / "bandplan.toml").bands == packs.bandplan("trial").bands


def test_bookmarks_keep_the_installed_plan(trial: Path) -> None:
    (trial / "pack.toml").write_text(MANIFEST + 'extends = "generic"\n')
    (trial / "bandplan.toml").unlink()
    assert packs.bandplan("trial").bands == packs.bandplan("generic").bands
    assert packs.channel("trial", 1100) == "One"
    assert packs.channel("generic", 1100) is None


def test_country_pack_register(trial: Path) -> None:
    (trial / "pack.toml").write_text(
        MANIFEST + 'register = "reduced"\norganisation_tokens = ["example"]\n'
    )
    table = (
        "# Invented 2000-01-01\n" + ",".join(reference.COLUMNS) + "\n"
        "1100,10,,Trial,,,,,,Example\n1100,10,,Trial,,,,,,Unlisted\n"
    )
    (trial / reference.NAME).write_bytes(zstd.compress(table.encode()))
    (trial.parent.parent / reference.NAME).write_bytes(b"not for this pack")
    register = reference.register("trial", trial.parent.parent)
    assert register is not None
    assert [u.name for u in register.possible_users(1100)] == ["Example", ""]
    assert reference.register("generic", trial.parent.parent) is None
    assert reference.register("generic") is None
    snapshot = reference.register("trial")
    assert snapshot is not None
    assert [u.name for u in snapshot.possible_users(1100)] == ["Example", ""]


def test_overlay_uses_fetched_register_only_for_its_adapter(
    trial: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def offline(*args: object, **kwargs: object) -> None:
        pytest.fail("selecting a pack must not download a register")

    monkeypatch.setattr(urllib.request, "urlopen", offline)
    installed = trial.parent.parent / "installed" / "uk"
    installed.mkdir(parents=True)
    monkeypatch.setattr(packs, "_BUNDLED", installed.parent)
    (installed / "pack.toml").write_text(
        MANIFEST.replace("trial", "uk")
        + 'register = "ofcom-wtr"\nregister_url = "https://example.invalid/"\n'
    )
    (installed / "bandplan.toml").write_text(PLAN)
    (trial / "pack.toml").write_text(MANIFEST + 'extends = "uk"\n')
    table = "# Invented 2000-01-01\n" + ",".join(reference.COLUMNS) + "\n1100,10,,Trial,,,,,,\n"
    (installed / reference.NAME).write_bytes(zstd.compress(table.replace("Trial", "Base").encode()))
    (trial.parent / reference.NAME).write_bytes(zstd.compress(table.encode()))
    for snapshot in (
        reference.register("uk"),
        reference.register("trial"),
        reference.register("trial", trial),
    ):
        assert snapshot is not None
        assert [u.licence for u in snapshot.possible_users(1100)] == ["Base"]
    register = reference.register("trial", trial.parent)
    assert register is not None
    assert [u.licence for u in register.possible_users(1100)] == ["Trial"]


def test_invalid_reference_tables_are_errors(trial: Path) -> None:
    (trial / "pack.toml").write_text(MANIFEST + 'register = "reduced"\n')
    (trial / reference.NAME).write_bytes(zstd.compress(b"missing header"))
    (trial / "allocations.json").write_text('{"bands":[[2000,1000,"Example",true]]}')
    with pytest.raises(reference.RegisterError, match=r"register\.csv\.zst"):
        reference.register("trial", trial.parent)
    with pytest.raises(ConfigError, match=r"allocations\.json"):
        reference.allocations("trial", 1100)


@pytest.mark.parametrize(
    ("filename", "contents", "reason"),
    [
        ("pack.toml", MANIFEST.replace("trial", "other"), "id"),
        ("pack.toml", MANIFEST.replace("1", "2"), "version"),
        ("pack.toml", MANIFEST + 'register="unknown"', "register"),
        ("pack.toml", MANIFEST + 'register="ofcom-wtr"', "bundled"),
        ("pack.toml", MANIFEST + 'register_url="other"', "register_url"),
        ("pack.toml", MANIFEST + 'organisation_tokens=["example"]', "organisation_tokens"),
        ("pack.toml", MANIFEST + 'extends="../other"', "extends"),
        ("pack.toml", MANIFEST + 'extends="trial"', "extends"),
        ("pack.toml", MANIFEST + "extra=true", "extra"),
        ("channels.toml", CHANNELS.replace("= 5", "= -1"), "slack_hz"),
        ("channels.toml", CHANNELS.replace("1500", "1100"), "duplicate"),
        ("channels.toml", CHANNELS.replace("1500", "true"), "int"),
    ],
)
def test_country_pack_rejects_bad_data(
    trial: Path, filename: str, contents: str, reason: str
) -> None:
    (trial / filename).write_text(contents)
    with pytest.raises(ConfigError, match=reason) as caught:
        packs.bandplan("trial")
    assert filename in str(caught.value)
