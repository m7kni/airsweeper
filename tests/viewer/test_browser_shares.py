"""Check the browser jobs' selection without starting Chromium or Docker."""

import os
import subprocess
import sys
from pathlib import Path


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
        selected.extend(checks)
    assert sorted(selected) == sorted(names)
    for invalid in ("0/4", "5/4", "1/0", "12/12", "all"):
        result = run(invalid)
        assert result.returncode != 0
        assert not result.stdout

    just.write_text("#!/bin/sh\nexit 7\n")
    assert run("1/4").returncode == 7
