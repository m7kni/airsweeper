"""SDRplay user inputs. Substitute an invented receiver at the driver boundary."""

from pathlib import Path

import pytest

from airsweeper import agent, cli, config, sources
from airsweeper.sources.synthetic import Synthetic

LOCAL = """[[radio]]
label = "test"
driver = "sdrplay"
soapy_driver = "sdrplay"
allowed_drivers = ["sdrplay"]
bias_t = false
"""
REMOTE = """[[radio]]
label = "test"
driver = "sdrplay"
soapy_driver = "remote"
allowed_drivers = ["remote"]
device_args = { remote = "receiver.invalid", "remote:driver" = "sdrplay" }
bias_t = false
"""


def migration(error: str) -> None:
    compact = error.replace(" ", "")
    assert "rfgr=0" in compact and "ifgr=40" in compact
    assert "receiver.invalid" not in error


@pytest.mark.parametrize("radio", [LOCAL, REMOTE])
@pytest.mark.parametrize("setting", ["gain = 0", "[[pass]]\nname = 'quick'\ngain = 12.5"])
def test_numeric_gain_rejected(
    radio: str, setting: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "config.toml").write_text(radio + setting)
    assert cli.main(["check-bandplan", "--data", str(tmp_path)]) != 0, (
        "accepted combined SDRplay gain"
    )
    migration(capsys.readouterr().err)


@pytest.mark.parametrize(
    "setting",
    [
        "gains = {rfgr=1, ifgr=19}",
        "gains = {rfgr=0, ifgr=60}",
        "gains = {rfgr=-1, ifgr=40}",
        "gains = {rfgr=28, ifgr=40}",
        "gains = {rfgr=0.5, ifgr=40}",
        "gains = {rfgr=0, ifgr=40.5}",
        "agc = true\ngains = {rfgr=1, ifgr=40}",
    ],
)
def test_bad_reductions(setting: str, tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(LOCAL + setting)
    with pytest.raises(config.ConfigError):
        config.load(path)


@pytest.mark.parametrize("radio", [LOCAL, REMOTE])
def test_generic_soapy_cannot_bypass_isolation(radio: str, tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    alias = radio.replace('driver = "sdrplay"', 'driver = "soapy"', 1)
    path.write_text(alias + "gain=0")
    with pytest.raises(config.ConfigError) as error:
        config.load(path)
    migration(str(error.value))
    path.write_text(alias)
    with pytest.raises(config.ConfigError, match="separate process"):
        config.load(path)


def test_discovered_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "config.toml").write_text('[[pass]]\nname="quick"\ngain=0')
    monkeypatch.setattr(sources, "discover", lambda problems: [config.Radio("test", "sdrplay")])
    monkeypatch.setattr(sources, "describe", lambda *a, **kw: pytest.fail("probed a receiver"))
    assert cli.main(["plan", "--data", str(tmp_path)]) != 0
    migration(capsys.readouterr().err)


@pytest.mark.parametrize("where", ["start", "tuner", "watch", "duo"])
def test_before_open(
    where: str, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AIRSWEEPER_LOCKS", str(tmp_path / "locks"))
    monkeypatch.setattr(sources, "_driver", lambda radio: pytest.fail("opened a receiver"))
    text = LOCAL
    args = ["agent", "--configured", "--radio", "test", "--gain", "0"]
    if where == "duo":
        tuner = LOCAL + 'device_args = { mode = "DT" }\ngains = {rfgr=1, ifgr=40}\n'
        text = (
            tuner + tuner.replace('"test"', '"other"') + 'channel=1\n[[pass]]\nname="quick"\ngain=0'
        )
        args = ["record-duo", "--pass", "quick", "--out", str(tmp_path)]
    elif where != "start":
        path = tmp_path / "watch.toml"
        path.write_text(f"""[[tuner]]
label = "test"
antenna = "beam"
{"gain=0" if where == "tuner" else ""}
[[watch]]
centre_hz = 100000000
rate_hz = 2000000
chunks = 2
{"gain=0" if where == "watch" else ""}
""")
        args = ["agent", "--configured", "--roving", str(path)]
    (tmp_path / "config.toml").write_text(text)
    assert cli.main([*args, "--data", str(tmp_path)]) != 0
    migration(capsys.readouterr().err)


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ("", {"rfgr": 0, "ifgr": 40}),
        ("agc=true", {"rfgr": 0}),
        ("agc=true\ngains={rfgr=2}", {"rfgr": 2}),
        ("gains={rfgr=3,ifgr=59}", {"rfgr": 3, "ifgr": 59}),
    ],
)
def test_agent_stages_and_control(
    settings: str,
    expected: dict[str, int],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def invented(radio: config.Radio) -> Synthetic:
        assert radio.gains == expected
        assert radio.bias_t is False
        return Synthetic()

    monkeypatch.setenv("AIRSWEEPER_LOCKS", str(tmp_path / "locks"))
    monkeypatch.setattr(sources, "_driver", invented)
    monkeypatch.setattr(agent, "_commands", lambda continuous: iter(["gain 0", "quit"]))
    (tmp_path / "config.toml").write_text(REMOTE + 'gain="auto"\n' + settings)
    assert cli.main(["agent", "--data", str(tmp_path), "--configured", "--radio", "test"]) != 0
    migration(capsys.readouterr().err)
