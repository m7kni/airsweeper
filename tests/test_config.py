"""config.toml."""

from __future__ import annotations

from pathlib import Path

import pytest

from airsweeper.config import DEFAULT_PASSES, Config, ConfigError, Radio, load
from airsweeper.sources import FOUND, share, shared
from airsweeper.sources.base import RadioInfo


def read(folder: Path, text: str) -> Config:
    path = folder / "config.toml"
    path.write_text(text)
    return load(path)


def test_no_file_means_defaults(tmp_path: Path) -> None:
    config = load(tmp_path / "config.toml")
    assert config.passes == DEFAULT_PASSES
    assert config.content.store_for == ()
    assert config.web.listen == "127.0.0.1"


def test_a_full_file(tmp_path: Path) -> None:
    config = read(
        tmp_path,
        """
country = "uk"
[storage]
reserve_gb = 5
[[radio]]
label = "loft-1"
driver = "airspy"
gain = 14
[[pass]]
name = "one"
ranges_mhz = [[430, 440], [868, 870.5]]
seconds = 20
""",
    )
    assert config.storage.reserve_gb == 5.0
    assert config.radios[0].gain == 14
    assert config.passes[0].ranges_mhz == ((430.0, 440.0), (868.0, 870.5))


def test_radio_settings_cross_recorder_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = read(
        tmp_path,
        """
[[radio]]
label = "fixture-a"
driver = "soapy"
antenna = "RX"
antenna_port = 0
bias_t = false
ppm = -1.25
agc = false
bandwidth_hz = 1200000
clock_source = "gpsdo"
time_source = "external"
soapy_driver = "remote"
channel = 1
allowed_drivers = ["remote"]
device_args = { remote = "receiver.invalid", "remote:driver" = "fixture" }
stream_args = { "remote:mtu" = 1400, "remote:window" = 65536 }
[radio.gains]
lna = 8
mixer = -2.5
vga = 11

[[radio]]
label = "fixture-b"
driver = "rtlsdr"
direct_sampling = 2
""",
    )
    monkeypatch.setenv(FOUND, "[]")
    a = RadioInfo("soapy", 100_000, 10_000_000, (2_000_000,), 0.8, (0.0,), "ci16_le")
    b = RadioInfo("rtlsdr", 100_000, 10_000_000, (1_000_000,), 0.8, (0.0,), "cu8")
    share([(config.radios[0], a), (config.radios[1], b)])
    assert shared() == [
        (
            Radio(
                "fixture-a",
                "soapy",
                antenna="RX",
                antenna_port=0,
                bias_t=False,
                ppm=-1.25,
                agc=False,
                gains={"lna": 8.0, "mixer": -2.5, "vga": 11.0},
                bandwidth_hz=1_200_000,
                clock_source="gpsdo",
                time_source="external",
                soapy_driver="remote",
                channel=1,
                allowed_drivers=("remote",),
                device_args={"remote": "receiver.invalid", "remote:driver": "fixture"},
                stream_args={"remote:mtu": 1400, "remote:window": 65_536},
            ),
            a,
        ),
        (Radio("fixture-b", "rtlsdr", direct_sampling=2), b),
    ]
    assert config.radios[1].bias_t is None
    assert config.radios[1].agc is None


@pytest.mark.parametrize(
    ("settings", "field"),
    [
        ("antenna = ' '", "antenna"),
        ("antenna_port = -1", "antenna_port"),
        ("bias_t = 0", "bias_t"),
        ("ppm = nan", "ppm"),
        ("agc = 'off'", "agc"),
        ("gains = { lan = 2 }", "gains"),
        ("gains = { lna = true }", "gains"),
        ("gains = { vga = inf }", "gains"),
        ("bandwidth_hz = 0", "bandwidth_hz"),
        ("direct_sampling = 3", "direct_sampling"),
        ("clock_source = 'auto'", "clock_source"),
        ("time_source = 'auto'", "time_source"),
    ],
)
def test_rejects_invalid_front_end_setting(tmp_path: Path, settings: str, field: str) -> None:
    with pytest.raises(ConfigError, match=field):
        read(tmp_path, f"[[radio]]\nlabel = 'fixture'\ndriver = 'rtlsdr'\n{settings}\n")


@pytest.mark.parametrize(
    ("settings", "field"),
    [
        ("direct_sampling = 0", "direct_sampling"),
        ("channel = -1", "channel"),
        ("channel = 1", "explicit soapy_driver"),
        ("soapy_driver = 'fixture'", "allowed_drivers"),
        ("soapy_driver = 'sdrplay'\nallowed_drivers = ['sdrplay']", "separate process"),
        ("soapy_driver = 'remote'\nallowed_drivers = ['remote']", "endpoint"),
        ("soapy_driver = 'bladerf'\ndevice_args = { driver = 'fixture' }", "device_args"),
        ("soapy_driver = 'bladerf'\nstream_args = { 'remote:mtu' = 1400 }", "stream_args"),
        (
            """soapy_driver = 'remote'
allowed_drivers = ['remote']
device_args = { remote = 'receiver.invalid' }
stream_args = { 'remote:window' = 0 }
""",
            "stream_args",
        ),
    ],
)
def test_rejects_invalid_soapy_setting(tmp_path: Path, settings: str, field: str) -> None:
    with pytest.raises(ConfigError, match=field):
        read(tmp_path, f"[[radio]]\nlabel = 'fixture'\ndriver = 'soapy'\n{settings}\n")


@pytest.mark.parametrize(
    ("text", "says"),
    [
        ("contry = 'uk'", "contry"),
        ("[storage]\nreserve = 5", "reserve"),
        ("[storage]\nreserve_gb = 'much'", "reserve_gb"),
        ("[storage]\nlossless = 1", "lossless"),
        ("[[radio]]\nlabel = 'a'", "driver"),
        ("[[radio]]\nlabel = 'a'\ndriver = 'x'\ngain = 'loud'", "gain"),
        ("[[radio]]\nlabel = 'a b'\ndriver = 'x'", "label"),
        ("[[pass]]\nname = 'p'\nranges_mhz = [[2, 1]]", "low to high"),
        ("[[pass]]\nname = 'p'\nseconds = 0", "seconds"),
        ("country = ", "config.toml"),
    ],
)
def test_mistakes_are_named(tmp_path: Path, text: str, says: str) -> None:
    with pytest.raises(ConfigError, match=says):
        read(tmp_path, text)
