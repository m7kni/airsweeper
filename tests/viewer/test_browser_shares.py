"""Check the browser jobs' selection without starting Chromium or Docker."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tools.viewer import share


def test_browser_shares_balance_slow_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    folder = Path("tools/viewer")
    folder.mkdir(parents=True)
    weights = {"a": 30, "b": 10, "c": 30, "d": 10}
    for name in weights:
        (folder / f"check_{name}.py").touch()
    monkeypatch.setattr(share, "SECONDS", weights, raising=False)
    totals: list[int] = []

    def record_checks(_command: str, args: list[str]) -> None:
        totals.append(sum(weights[name] for name in args[2:]))

    monkeypatch.setattr(os, "execvp", record_checks)
    for part in ("1/2", "2/2"):
        monkeypatch.setattr(sys, "argv", ["share.py", part])
        share.main()
    assert max(totals) <= 1.25 * min(totals), "browser share weights differ by more than 25%"


def test_browser_shares_cover_each_check_once(tmp_path: Path) -> None:
    folder = tmp_path / "tools/viewer"
    folder.mkdir(parents=True)
    names = [f"screen_{i}" for i in range(11)]
    for name in reversed(names):
        (folder / f"check_{name}.py").touch()
    (folder / "helper.py").touch()
    just = tmp_path / "just"
    just.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    just.chmod(0o700)
    script = Path(__file__).resolve().parents[2] / "tools/viewer/share.py"

    def run(share: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, script, share],
            check=False,
            cwd=tmp_path,
            env={**os.environ, "PATH": str(tmp_path)},
            capture_output=True,
            text=True,
            timeout=10,
        )

    selected = []
    for part in range(1, 5):
        result = run(f"{part}/4")
        assert result.returncode == 0, "browser share did not run: " + result.stderr
        recipe, *checks = result.stdout.splitlines()
        assert recipe == "viewer-check"
        assert len(checks) in (2, 3)
        assert checks == sorted(checks)
        selected.extend(checks)
    assert sorted(selected) == sorted(names)
    result = run("10/12")
    assert result.returncode == 0
    recipe, name = result.stdout.splitlines()
    assert recipe == "viewer-check" and name in names
    for invalid in ("0/4", "5/4", "1/0", "12/12", "all"):
        result = run(invalid)
        assert result.returncode != 0
        assert not result.stdout

    bad_name = folder / "check_bad-name.py"
    bad_name.touch()
    result = run("1/1")
    assert result.returncode != 0
    assert not result.stdout
    bad_name.unlink()

    just.write_text("#!/bin/sh\nexit 7\n")
    assert run("1/4").returncode == 7
