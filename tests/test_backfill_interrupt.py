"""Interrupt the command alone with two spawned readers still busy."""

import os
import signal
import subprocess
import sys
import threading
import time
from contextlib import suppress
from multiprocessing import parent_process

from airsweeper.cli import main
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement
from tests.helpers import record


def _busy(work, token):
    # Only the second arrival signals the command. Neither worker receives it.
    try:
        (work.folder / "first").touch(exist_ok=False)
    except FileExistsError:
        parent = parent_process()
        assert parent and parent.pid
        (work.folder / "sent").write_text(str(time.monotonic()))
        os.kill(parent.pid, signal.SIGINT)
    threading.Event().wait(10)
    (work.folder / "expired").touch()
    raise RuntimeError("reader was left running")


def test_parallel_backfill_parent_interrupt(tmp_path):
    for seed in (11, 12):
        _, reader = record(
            tmp_path,
            [Placement(generators()["pocsag"], 200031000, 24)],
            seconds=4,
            centre_hz=200000000,
            rate_hz=200000,
            seed=seed,
            name=f"case{seed}",
        )
        reader.close()
    assert (
        main(
            [
                "harvest",
                "--data",
                str(tmp_path),
                "--retain",
                "--channel",
                "200031000:15000:observe",
                str(tmp_path),
            ]
        )
        == 0
    )
    args = [
        "backfill",
        "--data",
        str(tmp_path),
        "--reader",
        "pocsag",
        "--kind",
        "signal",
        "--apply",
        "--jobs",
        "2",
    ]
    # Check the lock and children before interpreter shutdown can clean up for us.
    command = """
import fcntl, multiprocessing, sys, time
from pathlib import Path
from airsweeper.cli import main
from airsweeper.harvest import backfill
from tests.test_backfill_interrupt import _busy
folder = Path(sys.argv[1])
backfill._timed_scan = _busy
assert main(sys.argv[2:]) == 0
with (folder / 'harvest.lock').open('a') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert not multiprocessing.active_children()
    (folder / 'released').write_text(str(time.monotonic()))
"""
    with subprocess.Popen(
        [sys.executable, "-c", command, str(tmp_path), *args], start_new_session=True
    ) as proc:
        try:
            assert proc.wait(timeout=45) == 0
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            raise
    elapsed = float((tmp_path / "released").read_text()) - float((tmp_path / "sent").read_text())
    assert not (tmp_path / "expired").exists(), (
        "backfill waited for busy readers after interruption"
    )
    assert elapsed < 5
    assert main(args) == 0
