"""Run CI's paths step on invented Git trees, including the first-parent PR diff."""

import os
import subprocess
from pathlib import Path
from textwrap import dedent

import pytest

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml"
FULL = {"ordinary", "database", "browser", "bench", "image"}
SCREEN = "src/airsweeper/viewer/static/screens/calls.css"
BENCH = "src/airsweeper/bench.py"


def classify(root: Path, paths: tuple[str, ...], event: str = "pull_request") -> set[str]:
    """Compare a deletion and additions, reading exactly the outputs consumed by CI."""
    step = WORKFLOW.read_text().split("- id: paths\n", 1)[1].split("run: |\n", 1)[1]
    script = dedent(step.split("\n      - ", 1)[0])
    env = {"PATH": os.environ["PATH"], "HOME": str(root), "GIT_CONFIG_NOSYSTEM": "1"}

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=root, env=env, check=True, timeout=10)

    def commit() -> None:
        git(
            "-c",
            "user.name=test",
            "-c",
            "user.email=test.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "test",
        )

    git("init", "-q")
    removed = root / paths[0] if paths else None
    if removed:
        removed.parent.mkdir(parents=True, exist_ok=True)
        removed.write_text("same content")
        git("add", "--", paths[0])
    commit()
    if removed:
        git("rm", "-q", "--", paths[0])
    for path in paths[1:]:
        added = root / path
        added.parent.mkdir(parents=True, exist_ok=True)
        added.write_text("same content")
        git("add", "--", path)
    commit()
    output = root / "output"
    subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=root,
        env={**env, "EVENT": event, "BEFORE": "HEAD^1", "GITHUB_OUTPUT": str(output)},
        check=True,
        timeout=10,
    )
    flags = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert flags.keys() == FULL | {"release"}
    assert set(flags.values()) <= {"true", "false"}
    return {name for name, value in flags.items() if value == "true"}


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        ((BENCH,), FULL - {"database", "browser"}),
        (("README.md", "docs/guide.md"), FULL - {"database", "browser"}),
        ((SCREEN,), {"ordinary", "browser", "image"}),
        (("src/airsweeper/viewer/static/screens/calls.js",), FULL - {"bench"}),
        (("tests/test_bench.py",), FULL - {"database", "browser"}),
        (("tests/viewer/test_export.py",), {"database"}),
        (("tests/viewer/test_static.py",), {"database"}),
        (("tests/viewer/test_signal.py",), {"database", "browser"}),
        (("tools/viewer/check_calls.py",), {"browser"}),
        (("docs/viewer/export.md",), {"database"}),
        (("docs/viewer/deploy.md",), {"image"}),
        (("docs/guide.md",), set()),
        ((BENCH, SCREEN), FULL - {"database"}),
        ((SCREEN, "tests/viewer/test_static.py"), FULL - {"bench"}),
        (("unknown", SCREEN), FULL),
        ((SCREEN, "uv.lock"), FULL),
        (("tests/shares.py",), FULL),
        (("src/airsweeper/viewer/static/app.js",), FULL - {"bench"}),
        (("src/airsweeper/viewer/static/screens/new.py",), FULL - {"bench"}),
        (("docs/line\nbreak.md",), FULL),
        ((), FULL),
    ],
)
def test_ci_paths(tmp_path: Path, paths: tuple[str, ...], expected: set[str]) -> None:
    assert classify(tmp_path, paths) == expected


@pytest.mark.parametrize("event", ["push", "workflow_dispatch", "merge_group", "unknown"])
def test_ci_paths_full_gate(tmp_path: Path, event: str) -> None:
    assert classify(tmp_path, (BENCH,), event) == (FULL | {"release"} if event == "push" else FULL)
