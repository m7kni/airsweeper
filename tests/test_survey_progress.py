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

        # Slow real survey reads, or block on the fourth. Separately hold the
        # first detector phase open to reproduce a slow detector on a busy runner.
        started = tmp_path / "started"
        blocked = tmp_path / "blocked"
        paused = tmp_path / "detector-paused"
        resume = tmp_path / "detector-resume"
        step = analyse.step_path(folder, meta.name, "examine")
        (tmp_path / "sitecustomize.py").write_text(f"""
import time
from pathlib import Path
from airsweeper.examine import Examiner
from airsweeper.sigmf import Reader

step = Path({str(step)!r})
paused = Path({str(paused)!r})
resume = Path({str(resume)!r})
read = Reader.read
ask = Examiner.ask
reads = 0

def slow(*args, **kwargs):
    global reads
    if step.read_text().endswith('|survey'):
        reads += 1
        if reads == 1:
            Path({str(started)!r}).touch()
        if reads == 4 and {stall!r}:
            Path({str(blocked)!r}).touch()
            time.sleep(60)
        time.sleep(0.15)
    return read(*args, **kwargs)

def pause(*args, **kwargs):
    found = ask(*args, **kwargs)
    if not kwargs.get('parallel', False) and not paused.exists():
        paused.touch()
        while not resume.exists():
            time.sleep(0.02)
    return found

Reader.read = slow
Examiner.ask = pause
""")
        monkeypatch.setenv("PYTHONPATH", str(tmp_path))
        runner._start("examine", "prepared", "examining", 1)
        (child,) = runner.children
        deadline = time.monotonic() + 20
        while child.process.poll() is None and not started.exists():
            assert time.monotonic() < deadline
            time.sleep(0.02)
        assert started.exists()
        short_stall_s = 1.0
        while runner.children:
            now = time.monotonic()
            assert now < deadline
            waiting = paused.exists() and not resume.exists()
            # A new marker resets the watchdog. Use the short limit only while
            # the last observed marker is a survey, including surveys after a gap.
            with monkeypatch.context() as watchdog:
                if child.step.endswith("|survey"):
                    watchdog.setattr(analyse, "STALL_S", short_stall_s)
                runner._watch(child)
            # Give the watchdog a full short interval with no detector progress
            # before releasing the child. A delayed parent cannot miss the pause.
            if waiting and now - child.changed > short_stall_s:
                assert child.step.partition("|")[2].startswith("detector:")
                resume.touch()
            time.sleep(0.02)
    if stall:
        assert blocked.exists()
        assert state(folder) == [("prepared", 1, "examine: survey took too long")]
    else:
        phase = child.step.partition("|")[2]
        assert state(folder) == [("done", 0, None)], f"examine stopped at {phase}: {child.killed}"
        assert child.process.returncode == 0
        assert resume.exists()
