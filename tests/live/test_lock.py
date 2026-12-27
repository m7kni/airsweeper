"""Every program that opens a radio takes its lock."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import airsweeper
from airsweeper import sources
from airsweeper.cli import main
from airsweeper.config import Radio
from airsweeper.sources import airspy, lock, rtlsdr
from airsweeper.sources.base import RadioInfo
from airsweeper.sources.synthetic import Synthetic
from tests.live.waiting import until

ROOT = Path(__file__).parents[2]

RADIO = Radio("made-up", "synthetic", "one")
SETTINGS = """[storage]
reserve_gb = 0
[web]
port = 1
[[radio]]
label = "made-up"
driver = "synthetic"
serial = "one"
rate_hz = 250000
[[pass]]
name = "short"
ranges_mhz = [[50.0, 50.1]]
seconds = 1
"""


@pytest.fixture(autouse=True)
def locks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    place = tmp_path / "locks"
    monkeypatch.setenv("AIRSWEEPER_LOCKS", str(place))
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    monkeypatch.delenv(sources.FOUND, raising=False)
    return place


def in_use() -> bool:
    return any(at <= time.time() for key in lock.keys(RADIO) for at in lock.claims(key))


@pytest.mark.parametrize("command", ["plan", "doctor", "record"])
def test_each_command_has_the_lock_while_it_has_the_radio(
    command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = []

    class Watched(Synthetic):
        def __init__(self) -> None:
            seen.append(in_use())

        def close(self) -> None:
            seen.append(in_use())

    monkeypatch.setattr("airsweeper.sources.synthetic.Synthetic", Watched)
    (tmp_path / "config.toml").write_text(SETTINGS)
    assert main([command, "--data", str(tmp_path)]) == 0
    assert seen
    assert all(seen)
    assert not in_use()


def test_run_has_the_lock_in_the_recorder_that_it_starts(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text(SETTINGS.replace("seconds = 1", "seconds = 30"))
    program = subprocess.Popen(
        [sys.executable, "-m", "airsweeper", "run", "--data", str(tmp_path)],
        cwd=ROOT,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        until(
            lambda: list((tmp_path / "recordings").glob("*.part")), 60, "a capture of the recorder"
        )
        assert in_use()
    finally:
        program.terminate()
        program.wait(30)
    until(lambda: not in_use(), what="the end of the lock")


def test_no_code_opens_a_radio_in_another_way() -> None:
    """The drivers and the programs that open radios are named in sources only."""
    drivers = {"Airspy", "RtlSdr", "Soapy"}
    programs = {
        "rtl_sdr", "rtl_tcp", "rtl_fm", "rtl_power", "airspy_rx", "airspyhf_rx", "hackrf_transfer",
        "SoapySDRUtil", "rx_sdr", "bladeRF-cli",
    }  # fmt: skip
    top = Path(airsweeper.__file__).parent
    calls, named = set(), set()
    for path in top.rglob("*.py"):
        where = str(path.relative_to(top))
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") in drivers:
                calls.add(where)
            if isinstance(node, ast.Constant) and node.value in programs:
                named.add(where)
    assert calls == {"sources/__init__.py"}
    # telemetry.py only has a list of names that it may report
    assert named <= {"sources/rtlsdr.py", "telemetry.py"}


INFO = RadioInfo("synthetic", 1, 2, (250_000,), 0.8, (0.0,), "ci16_le")


def test_live_asks_and_a_plan_takes(locks: Path) -> None:
    live = lock.Live(RADIO)
    with pytest.raises(lock.Refused, match="another live"):
        lock.Live(RADIO)
    live.publish(INFO)
    assert not live.wanted()
    # A plan for another radio reads what this one can do and leaves the user alone.
    assert sources.describe(RADIO) == INFO
    assert not live.wanted()
    other = lock.Live(Radio("other", "synthetic", "two"))
    live.close()
    plan = lock.Planned(RADIO)
    assert not other.wanted()
    with pytest.raises(lock.Refused, match="planned"):
        lock.Live(RADIO)
    second = lock.Planned(RADIO)  # two plans never wait for each other: the driver decides
    second.close()
    assert in_use()
    plan.close()
    lock.Live(RADIO).close()
    other.close()
    assert not any("one" in path.name for path in locks.iterdir()), "a serial number is private"


def test_a_plan_that_died_leaves_nothing(locks: Path) -> None:
    code = (
        "import os, time; from airsweeper.config import Radio; from airsweeper.sources import lock;"
        "p = lock.Planned(Radio('made-up', 'synthetic', 'one')); os._exit(9)"
    )
    subprocess.run([sys.executable, "-c", code], check=False)
    assert list(locks.glob("*.plan-*"))
    lock.Live(RADIO).close()
    assert not list(locks.glob("*.plan-*"))


def test_a_claim_that_cannot_be_understood_counts(locks: Path) -> None:
    plan = lock.Planned(RADIO, time.time() + 1000)
    lock.Live(RADIO).close()
    [path] = locks.glob("*.plan-*")
    path.write_text("nonsense")
    with pytest.raises(lock.Refused):
        lock.Live(RADIO)
    plan.close()


def test_a_process_that_only_has_the_same_number_is_left_alone(
    locks: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live = lock.Live(RADIO)
    [path] = locks.glob("*.live")
    said = json.loads(path.read_text())
    path.write_text(json.dumps(said | {"same": ["another", "1"]}))
    killed = []
    monkeypatch.setattr(os, "kill", lambda pid, _: killed.append(pid))
    assert not lock.clear(lock.keys(RADIO)[0], 0.1)
    assert not killed
    live.close()


def test_settings_that_can_mean_several_radios(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(airspy, "serials", lambda: ["00000000000000aa", "00000000000000bb"])
    one, two = (Radio("x", "airspy", serial) for serial in ("AA", "0xbb"))
    live = lock.Live(two)
    with pytest.raises(lock.Refused, match="exact serial"):
        lock.Live(Radio("x", "airspy"))
    monkeypatch.setattr(lock, "GRACE_S", 0.05)
    monkeypatch.setattr(lock.clear, "__defaults__", (0.05,))
    monkeypatch.setattr(os, "kill", lambda *_: None)
    plan = lock.Planned(Radio("x", "airspy"))  # it may open either of them
    assert live.wanted()
    live.close()
    for radio in (one, two):
        with pytest.raises(lock.Refused, match="planned"):
            lock.Live(radio)
    plan.close()
    # rtl_sdr also takes a part of a serial number
    monkeypatch.setattr(rtlsdr, "serials", lambda: ["12340001"])
    assert lock.keys(Radio("x", "rtlsdr", "0001")) == lock.keys(Radio("x", "rtlsdr", "12340001"))
