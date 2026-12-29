"""Only invented inputs. Neither native diagnostics nor file names may reach the report."""

import os
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import numpy as np
import pytest

from airsweeper.config import load
from airsweeper.sources import lock
from airsweeper.synth.sample_clock import clock_line
from airsweeper.synth.scene import mix, write_scene


def _check(name: str, path: Path, passed: int, failed: int) -> None:
    run = subprocess.run(
        [sys.executable, "-m", "tools.private_checks", name, str(path)],
        env={**os.environ, "AIRSWEEPER_LOCKS": str(path.parent / "locks")},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert run.returncode == int(bool(failed))
    assert run.stdout == f"passed={passed} failed={failed}\n"
    assert run.stderr == ""


def test_explicit_radios(tmp_path: Path) -> None:
    path = tmp_path / "private.toml"
    path.write_text('[[radio]]\nlabel="example"\ndriver="synthetic"\n')
    _check("hil", path, 1, 0)
    path.write_text('[[radio]]\nlabel="example"\ndriver="invented"\n')
    _check("hil", path, 0, 1)
    path.write_text("")
    _check("hil", path, 0, 1)


def test_does_not_displace_live_listener(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "private.toml"
    path.write_text('[[radio]]\nlabel="example"\ndriver="synthetic"\n')
    monkeypatch.setenv("AIRSWEEPER_LOCKS", str(tmp_path / "locks"))
    with closing(lock.Live(load(path).radios[0])) as listener:
        _check("hil", path, 0, 1)
        assert not listener.wanted()
    _check("hil", path, 1, 0)


def test_corpus_counts_matches_and_errors(tmp_path: Path) -> None:
    rate, centre = 512_000, 320_000_000
    iq = mix([], centre, rate, 2, np.random.default_rng(42))
    iq += clock_line(rate, 2, rate // 10, depth=0.02)
    write_scene(tmp_path, "tone", iq, centre, rate)
    path = tmp_path / "private.tsv"
    path.write_text(
        "sample-clock-line\ttone.sigmf-meta\ncarrier\ttone.sigmf-meta\ncarrier\tabsent.sigmf-meta\n"
    )
    _check("corpus", path, 1, 2)
    _check("corpus", tmp_path / "missing", 0, 1)
