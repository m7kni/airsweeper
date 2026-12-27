"""Nothing that a live user started outlives it, and the lock is not free before all of it is gone."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager, suppress
from datetime import datetime
from pathlib import Path

import pytest

from airsweeper.config import Radio
from airsweeper.sources import lock
from tests.live.programs import Bench, alive
from tests.live.simulated import VOICE_HZ
from tests.live.waiting import until

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="looks at processes in /proc")
RADIO = Radio("a", "synthetic", "made-up-1")


def is_free(path: Path) -> bool:
    with path.open() as file:
        try:
            fcntl.flock(file, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True


def has_radio(pid: int) -> bool:
    """Whether the simulated device is still open there. A process that is ending has closed it already."""
    for file in Path(f"/proc/{pid}/fd").glob("*"):
        with suppress(OSError):
            if file.readlink().suffix == ".usb":
                return True
    return False


@contextmanager
def watched(bench: Bench) -> Generator[None]:
    """Fails when the lock is free while a program of the live user still has the radio."""
    path, child = bench.root / "locks" / f"{lock.keys(RADIO)[0]}.live", child_of(bench)
    early, done = [], threading.Event()

    def look() -> None:
        while not done.wait(0.005):
            if is_free(path) and has_radio(child):
                early.append(time.time())

    thread = threading.Thread(target=look)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join()
    assert not early, "the lock was free while the program had the radio"


def child_of(bench: Bench) -> int:
    path = bench.root / "usb" / "made-up-1.child"
    return int(until(lambda: path.exists() and path.read_text(), what="the driver's program"))


def guard_of(bench: Bench) -> int:
    path = bench.root / "locks" / f"{lock.keys(RADIO)[0]}.live"
    return json.loads(path.read_text())["pid"]


def listen(bench: Bench, kind: str, how: str) -> tuple[subprocess.Popen[str], int]:
    # only the case of a driver that hangs may end because there are no samples
    bench.env["SIMULATED_STALL_S"] = "1" if how == "hang" else "100"
    service = bench.start()
    bench.fault("made-up-1", kind)
    bench.tune("a", VOICE_HZ)
    return service, child_of(bench)


def act(bench: Bench, service: subprocess.Popen[str], how: str) -> None:
    if how == "release":
        assert bench.post("/radios/a/release")[0] == 200
    elif how == "stop the service":
        service.send_signal(signal.SIGTERM)
    elif how == "kill the radio process":
        os.kill(bench.radio_process(), signal.SIGKILL)
    elif how == "kill the lock's owner":
        os.kill(guard_of(bench), signal.SIGKILL)
    elif how == "kill the service":
        service.kill()


WAYS = (
    "release", "stop the service", "hang", "kill the radio process", "kill the lock's owner",
    "kill the service",
)  # fmt: skip


@pytest.mark.parametrize("kind", ["silent", "stray"])
@pytest.mark.parametrize("how", WAYS)
def test_no_program_of_a_driver_is_left(bench: Bench, how: str, kind: str) -> None:
    service, child = listen(bench, kind, how)
    with watched(bench):
        act(bench, service, how)
        until(lambda: not alive(child), 12, "the end of the driver's program")


@pytest.mark.parametrize("kind", ["silent", "stray"])
@pytest.mark.parametrize("how", ["nothing else", *WAYS])
def test_a_plan_gets_the_radio_from_a_driver_with_a_program(
    bench: Bench, how: str, kind: str
) -> None:
    service, child = listen(bench, kind, how)
    began = time.time()
    with watched(bench):
        plan = bench.record()
        until(lambda: lock_claimed(bench), what="the claim of the plan")
        # the service may have given the radio up for the plan just before
        if alive(child) and how != "release":
            act(bench, service, how)
        assert plan.wait(40) == 0, plan.stdout and plan.stdout.read()
    assert not alive(child)
    [meta] = bench.planned()
    start = datetime.fromisoformat(meta["captures"][0]["core:datetime"]).timestamp()
    assert start - began < lock.GRACE_S + 5


def test_without_a_list_of_processes_the_group_is_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    """As on macOS, where a guard and what is below it can only be found by their group."""
    top = subprocess.Popen(
        ["/bin/sh", "-c", "trap '' TERM; sleep 600 & echo $!; wait"],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    assert top.stdout
    child = int(top.stdout.readline())
    monkeypatch.setattr(lock, "_numbers", lambda _: [])
    monkeypatch.setattr(lock, "_alive", lambda _: [])
    lock.end(top.pid)
    assert top.wait(5) == -signal.SIGKILL
    until(lambda: not alive(child), what="the end of the child")
    top.stdout.close()


def lock_claimed(bench: Bench) -> bool:
    return any((bench.root / "locks").glob("*.plan-*"))


@pytest.mark.parametrize("kind", ["silent", "stray"])
def test_a_plan_stops_a_program_that_nobody_else_can_stop(bench: Bench, kind: str) -> None:
    """The service and everything else that knew of the program are gone, so only the lock leads to it."""
    service, child = listen(bench, kind, "")
    service.send_signal(signal.SIGSTOP)
    owner, reader = guard_of(bench), bench.radio_process()
    os.kill(owner, signal.SIGKILL)
    if owner != reader:
        until(lambda: not alive(reader), what="the radio process ending with its parent")
    service.kill()
    service.wait()
    assert alive(child)
    with watched(bench):
        plan = bench.record()
        assert plan.wait(40) == 0, plan.stdout and plan.stdout.read()
    assert not alive(child)
    assert len(bench.planned()) == 1
