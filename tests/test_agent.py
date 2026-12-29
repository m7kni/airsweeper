"""Local command entry point, invented radios only."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

from airsweeper import cli, sigmf


@pytest.mark.parametrize(
    "flags",
    [
        ["--configured", "--slot", "1", "--control-dsn-file", "absent"],
        ["--synthetic", "--slot", "1"],
        ["--synthetic", "--slot", "0", "--control-dsn-file", "absent"],
        ["--synthetic", "--spool", "unused"],
        ["--synthetic", "--slot", "1", "--control-dsn-file", "absent", "--rate-hz", "32000"],
    ],
)
def test_viewer_control_needs_a_separate_synthetic_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], flags: list[str]
) -> None:
    assert cli.main(["agent", "--data", str(tmp_path), *flags]) != 0
    assert "viewer control" in capsys.readouterr().err


def test_agent_clips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    commands = "read 2\ntune 100002000\ngain 10\nread 1\nrecord\nread 2\nstop\nread 1\n"
    monkeypatch.setattr(sys, "stdin", io.StringIO(commands))
    args = ["agent", "--synthetic", "--data", str(tmp_path), "--history-bytes", "800"]
    assert cli.main(args) == 0
    results = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [r["end"] for r in results] == [n * 16384 for n in (2, 2, 2, 3, 3, 5, 5, 6)]
    path = tmp_path / "recordings" / results[-2]["file"]
    meta = sigmf.read_meta(path.with_suffix(".sigmf-meta"))
    assert (meta.centre_hz, meta.gain, meta.samples) == (100_002_000, 10, 100 + 2 * 16384)
    assert path.stat().st_size == meta.samples * 8
    monkeypatch.setattr(sys, "stdin", io.StringIO("record\ngain 1\n"))
    assert cli.main(args) != 0
    assert "stop recording first" in capsys.readouterr().err
