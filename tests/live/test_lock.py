"""Every program that opens a radio takes its lock."""

from __future__ import annotations

import ast
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import closing, contextmanager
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
    # Register cleanup even when run publishes capabilities into a previously unset variable.
    monkeypatch.setenv(sources.FOUND, "[]")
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


@pytest.mark.parametrize("scheduled", [False, True])
def test_independent_recorders_can_share_the_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scheduled: bool
) -> None:
    settings = SETTINGS.replace(
        "[[pass]]",
        """high_hz = 50100000
[[radio]]
label = "other"
driver = "synthetic"
serial = "two"
rate_hz = 250000
low_hz = 50100000
[[pass]]""",
    ).replace("50.1]]", "50.1], [51.0, 51.1]]")
    (tmp_path / "config.toml").write_text(settings)
    options = ["record", "--data", str(tmp_path), "--radio"]
    started = False

    class Overlap(Synthetic):
        def capture(self, *args, **kwargs):
            nonlocal started
            if not started:
                started = True
                # No supervisor or shared environment: the second CLI must discover both radios.
                command = [sys.executable, "-m", "airsweeper", *options, "other"]
                if scheduled:
                    command.extend(["--at", "2000-01-01T00:00:00Z"])
                result = subprocess.run(
                    command, check=False, capture_output=True, text=True, timeout=30
                )
                assert result.returncode == 0, result.stderr
                assert list((tmp_path / "recordings").glob("*_other.sigmf-meta"))
                with pytest.raises(lock.Refused, match="planned"):
                    sources.open_source(RADIO)
            return super().capture(*args, **kwargs)

    monkeypatch.setattr("airsweeper.sources.synthetic.Synthetic", Overlap)
    assert main([*options, RADIO.label]) == 0
    assert started
    assert list((tmp_path / "recordings").glob("*_made-up.sigmf-meta"))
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
    with pytest.raises(lock.Refused, match="planned"):
        lock.Planned(RADIO)
    assert in_use()
    plan.close()
    lock.Live(RADIO).close()
    other.close()
    assert not any("one" in path.name for path in locks.iterdir()), "a serial number is private"


def test_capabilities_arriving_during_discovery_expire_with_the_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with closing(lock.Planned(RADIO)) as owner:
        # The owner is opening its device when the other recorder asks about it.
        monkeypatch.setattr(time, "sleep", lambda _: owner.publish(INFO))
        assert sources.describe(RADIO, other=True) == INFO
        assert in_use()
        with pytest.raises(lock.Refused, match="planned"):
            sources.open_source(RADIO)
    assert lock.published(RADIO, recording=True) is None


def test_missing_rtl_serial_is_not_the_remaining_radio(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rtlsdr, "serials", lambda: ["present"])
    missing = Radio("x", "rtlsdr", "absent")
    with pytest.raises(lock.Refused, match="not plugged in"):
        lock.Live(missing)
    with pytest.raises(lock.Refused, match="not plugged in"):
        lock.Planned(missing)
    lock.Live(Radio("y", "rtlsdr", "present")).close()


def test_planned_overlap_is_refused_across_processes() -> None:
    with closing(lock.Planned(RADIO)):
        code = """from airsweeper.config import Radio
from airsweeper.sources import lock
try:
    lock.Planned(Radio('other-label', 'synthetic', 'one')).close()
except lock.Refused:
    print('refused')
"""
        result = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, timeout=30, check=True
        )
        assert result.stdout.strip() == "refused"
        lock.Planned(Radio("other", "synthetic", "two")).close()
    lock.Planned(RADIO).close()


@pytest.mark.parametrize("command", ["run", "record"])
def test_scheduled_handoff_never_releases_the_radio(
    command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from airsweeper.supervise import Supervisor

    (tmp_path / "config.toml").write_text(SETTINGS)
    original = sources.describe

    def describe(radio: Radio, **kwargs) -> RadioInfo:
        assert in_use(), "claim lost before description"
        return original(radio, **kwargs)

    def supervise(keeper: Supervisor) -> int:
        assert in_use(), "claim lost before spawn"
        with pytest.raises(lock.Refused):
            lock.Planned(RADIO)
        recorder = keeper.parts[0]
        try:
            keeper._look(recorder)
            assert recorder.process and recorder.process.wait(60) == 0
            keeper._look(recorder)
            assert not in_use(), "claim outlived the recorder"
        finally:
            keeper._end()
        return 0

    monkeypatch.setattr(sources, "describe", describe)
    monkeypatch.setattr(Supervisor, "run", supervise)
    assert main([command, "--data", str(tmp_path), "--at", "2000-01-01T00:00:00Z"]) == 0
    assert list((tmp_path / "recordings").rglob("*.sigmf-meta"))
    assert not in_use()


def test_scheduled_overlap_releases_the_other_radios(monkeypatch: pytest.MonkeyPatch) -> None:
    other_radio = Radio("other", "synthetic", "two")
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)

    def advance(seconds: float) -> None:
        nonlocal now
        now += seconds

    monkeypatch.setattr(time, "sleep", advance)
    with closing(lock.Planned(other_radio)):
        with pytest.raises(lock.Refused, match="planned"), lock.wait([RADIO, other_radio], now + 3):
            pytest.fail("a busy radio must stop the scheduled run")
        assert not in_use()
        lock.Planned(RADIO).close()
        with pytest.raises(lock.Refused, match="planned"):
            lock.Planned(other_radio)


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


# Has the lock like a live user. "read" only has the file open, and "lock" locks what it may only read.
HOLDER = """import fcntl, os, sys, time
handle = os.open(sys.argv[1], os.O_RDWR if sys.argv[2] == "hold" else os.O_RDONLY)
if sys.argv[2] != "read":
    fcntl.flock(handle, fcntl.LOCK_EX)
print("ready", flush=True)
time.sleep(600)
"""


@contextmanager
def other(path: Path, what: str) -> Generator[subprocess.Popen[str]]:
    program = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(path), what], stdout=subprocess.PIPE, text=True
    )
    try:
        assert program.stdout
        assert program.stdout.readline() == "ready\n"
        yield program
    finally:
        program.kill()
        program.wait()
        assert program.stdout
        program.stdout.close()


def name_in(path: Path, pid: int) -> None:
    """Write into the lock file that this process has the radio, with all that tells it apart from others."""
    started = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[19]
    path.write_text(json.dumps({"pid": pid, "same": [os.readlink("/proc/self/ns/pid"), started]}))


linux = pytest.mark.skipif(sys.platform != "linux", reason="looks at processes in /proc")


@linux
def test_a_process_that_the_lock_file_names_wrongly_is_left_alone(
    locks: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    live = lock.Live(RADIO)  # held here, and a plan never stops itself
    [path] = locks.glob("*.live")
    monkeypatch.setattr(lock.clear, "__defaults__", (0.05,))
    with other(path, "read") as reader, subprocess.Popen(["sleep", "600"]) as unrelated:
        try:
            for victim in (unrelated, reader):
                name_in(path, victim.pid)
                lock.Planned(RADIO).close()
                assert victim.poll() is None
                assert f"process {victim.pid}" in capsys.readouterr().err
        finally:
            unrelated.kill()
    live.close()


@linux
def test_only_the_real_holder_is_stopped(locks: Path) -> None:
    lock.Live(RADIO).close()
    [path] = locks.glob("*.live")
    with other(path, "hold") as holder, other(path, "read") as reader:
        name_in(path, reader.pid)
        assert lock.clear(path.stem, 0.05)
        assert holder.wait(5) == -signal.SIGKILL
        assert reader.poll() is None


@linux
def test_a_lock_on_a_file_that_was_opened_to_read_proves_nothing(locks: Path) -> None:
    """Any user can do that, and can hand the open file to a process of somebody else."""
    lock.Live(RADIO).close()
    [path] = locks.glob("*.live")
    with other(path, "lock") as program:
        assert not lock.clear(path.stem, 0.05)
        assert program.poll() is None


@linux
def test_a_process_with_a_number_that_was_used_before_is_left_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with subprocess.Popen(["sleep", "600"]) as later, subprocess.Popen(["sleep", "600"]) as earlier:
        try:
            grip = os.pidfd_open(earlier.pid)
            earlier.kill()
            earlier.wait()
            monkeypatch.setattr(os, "pidfd_open", lambda _: grip)
            lock._kill([later.pid], lambda _: True)
            time.sleep(0.1)
            assert later.poll() is None
        finally:
            later.kill()
            earlier.kill()


def test_only_its_owner_can_write_a_lock_file(locks: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mask = os.umask(0o077)
    try:
        live, plan = lock.Live(RADIO), lock.Planned(RADIO, time.time() + 1000)
    finally:
        os.umask(mask)
    assert {path.stat().st_mode & 0o777 for path in locks.iterdir()} == {0o644}
    plan.close()
    live.close()
    [path] = locks.iterdir()
    path.chmod(0o666)
    lock.Live(RADIO).close()
    assert path.stat().st_mode & 0o777 == 0o644
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
    with pytest.raises(lock.Refused, match="another user"):
        lock.Live(RADIO)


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
