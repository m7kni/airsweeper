"""Stands between the live service and the process that has a radio, so that nothing of it is left behind.

A driver can start a program that has the radio, such as rtl_sdr. That program would live on when the radio process
is killed or hangs. The guard takes the radio's lock, starts the radio process, and does nothing else that could hang.
When the radio process has ended, however that came about, the guard stops everything below it and goes last. Only
then is the lock free.

- It leads a process group of its own. On Linux it also adopts every process below it that loses its parent, so one
  that left the group is found as well.
- When the service goes, the radio process sees its commands end and puts its recording away. After LEFT_S it is killed.
- When the guard itself is killed, Linux kills the radio process with it. What that had started still has the lock, by
  which the service or a planned recording finds it.
- macOS has neither of these two: there a program that left the group can stay.

Usage: python -m airsweeper.live.guard COMMAND ..., with the radio as a line of JSON on stdin.
"""

from __future__ import annotations

import ctypes
import json
import os
import signal
import subprocess
import sys
import time
from contextlib import suppress

from airsweeper.config import Radio
from airsweeper.sources import SourceError, lock

GIVEN = "AIRSWEEPER_LIVE"  # what the radio process gets from its guard
LEFT_S = (
    3.0  # for the radio process to end after the service. A plan waits a little longer than this
)
PR_SET_PDEATHSIG = 1
PR_SET_CHILD_SUBREAPER = 36


def _prctl(option: int, value: int) -> None:
    if sys.platform == "linux":
        ctypes.CDLL(None).prctl(option, *(ctypes.c_ulong(n) for n in (value, 0, 0, 0)))


def given() -> tuple[Radio, lock.Live]:
    """For the radio process: its radio and the lock. From here on it dies with its guard."""
    found = json.loads(os.environ.pop(GIVEN))
    _prctl(PR_SET_PDEATHSIG, signal.SIGKILL)
    if os.getppid() != found["guard"]:  # it went before Linux knew
        os._exit(1)
    handle = found["lock"]

    class Popen(subprocess.Popen):
        """Gives the lock to every program that is started from here, so that no driver can forget it."""

        def __init__(self, *args, pass_fds=(), **more) -> None:
            super().__init__(*args, pass_fds=(*pass_fds, handle), **more)

    vars(subprocess)["Popen"] = Popen
    return Radio(**found["radio"]), lock.Live.inherited(found["key"], handle)


def _finish() -> None:
    """Stop all that is left below this process. It does not return while there is something."""
    while True:
        lock.kill(lock.below(os.getpid()))
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            break
        time.sleep(0.01)
    if sys.platform != "linux" and os.getpgrp() == os.getpid():
        os.killpg(0, signal.SIGKILL)  # this process too, as it cannot see who else is in its group


def main() -> int:
    # A stop is for the service, which then says what to do. See airsweeper.live.radio.
    for number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(number, signal.SIG_IGN)
    with suppress(PermissionError):  # it leads a group already
        os.setsid()
    service = os.getppid()
    typed = b""
    # One byte at a time, because the rest is for the radio process.
    while not typed.endswith(b"\n"):
        if not (more := os.read(0, 1)):
            return 1
        typed += more
    radio = json.loads(typed)
    try:
        held = lock.Live(Radio(**radio))
    except SourceError as error:
        said = {"kind": "gone", "bytes": 0, "why": str(error), "planned": False}
        os.write(1, json.dumps(said).encode() + b"\n")
        return 1
    _prctl(PR_SET_CHILD_SUBREAPER, 1)
    given = {"radio": radio, "key": held.key, "lock": held.handle, "guard": os.getpid()}
    try:
        child = subprocess.Popen(
            sys.argv[1:], env=os.environ | {GIVEN: json.dumps(given)}, pass_fds=(held.handle,)
        )
        # The two pipes belong to the radio process alone, or their end would not be seen.
        nothing = os.open(os.devnull, os.O_RDWR)
        os.dup2(nothing, 0)
        os.dup2(nothing, 1)
        limit = 0.0
        while child.poll() is None:
            if os.getppid() != service:
                limit = limit or time.monotonic() + LEFT_S
                if time.monotonic() > limit:
                    child.kill()
            time.sleep(0.03)
        return 1 if child.returncode else 0
    finally:
        _finish()


if __name__ == "__main__":
    sys.exit(main())
