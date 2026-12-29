"""Only a survey that stops making progress should trip the watchdog."""

from __future__ import annotations

import time
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from airsweeper import analyse
from airsweeper.config import Config, Storage
from airsweeper.sigmf import write_meta
from airsweeper.storage import Folder
from tests.helpers import record
from tests.test_program import state


@pytest.mark.parametrize(("stall", "gap"), [(False, False), (False, True), (True, False)])
def test_examine_survey_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stall: bool, gap: bool
) -> None:
    folder = Folder(tmp_path)
    folder.make()
    meta, reader = record(folder.recordings, [], seconds=2, rate_hz=50_000)
    reader.close()
    if gap:
        write_meta(folder.recordings, replace(meta, gaps=((50_000, 10),)))
    config = Config(storage=Storage(reserve_gb=0.001))
    with closing(analyse.Analyser(folder, config)) as runner:
        runner._start("prepare", "ready", "preparing", 1)
        (child,) = runner.children
        child.process.wait(timeout=20)
        runner._watch(child)
        assert state(folder) == [("prepared", 0, None)]

        # Slow down real reads in the examine child only. The same recording
        # either makes steady progress or blocks on its fourth read.
        started = tmp_path / "started"
        blocked = tmp_path / "blocked"
        (tmp_path / "sitecustomize.py").write_text(f"""
import time
from pathlib import Path
from airsweeper.sigmf import Reader

read = Reader.read
reads = 0

def slow(*args, **kwargs):
    global reads
    reads += 1
    if reads == 1:
        Path({str(started)!r}).touch()
    if reads == 4 and {stall!r}:
        Path({str(blocked)!r}).touch()
        time.sleep(60)
    time.sleep(0.15)
    return read(*args, **kwargs)

Reader.read = slow
""")
        monkeypatch.setenv("PYTHONPATH", str(tmp_path))
        runner._start("examine", "prepared", "examining", 1)
        (child,) = runner.children
        deadline = time.monotonic() + 20
        while child.process.poll() is None and not started.exists():
            assert time.monotonic() < deadline
            time.sleep(0.02)
        assert started.exists()
        monkeypatch.setattr(analyse, "STALL_S", 1.0)
        while runner.children:
            assert time.monotonic() < deadline
            runner._watch(child)
            time.sleep(0.02)
    if stall:
        assert blocked.exists()
        assert state(folder) == [("prepared", 1, "examine: survey took too long")]
    else:
        assert state(folder) == [("done", 0, None)]
