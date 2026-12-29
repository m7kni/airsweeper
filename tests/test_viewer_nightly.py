"""Exercise the scheduled shell selection without downloading or starting browsers."""

import subprocess
from pathlib import Path
from textwrap import dedent

import pytest


@pytest.mark.parametrize(
    ("browser", "arguments"),
    [
        ("chromium", ["--axe", "/test folder/axe.min.js"]),
        ("firefox", ["journeys", "--browser", "firefox"]),
        ("webkit", ["journeys", "--browser", "webkit"]),
    ],
)
def test_nightly_selection(tmp_path: Path, browser: str, arguments: list[str]) -> None:
    workflow = Path(".github/workflows/viewer-nightly.yml")
    assert workflow.is_file(), "no nightly viewer workflow"
    text = workflow.read_text()
    assert "schedule:" in text
    matrix = next(line for line in text.splitlines() if line.strip().startswith("browser: ["))
    assert browser in matrix.split("[", 1)[1].rstrip("]").replace(",", " ").split()
    assert "BROWSER: ${{ matrix.browser }}" in text
    _, marker, step = text.partition("- name: Run viewer checks\n")
    assert marker
    script = dedent(step.split("run: |\n", 1)[1].split("\n      - ", 1)[0])
    # Stand in for just at the process boundary. A failed check must fail the job.
    result = subprocess.run(
        ["bash", "-ec", 'just() { printf "%s\\n" "$@"; return 17; }\n' + script],
        cwd=tmp_path,
        env={"BROWSER": browser, "RUNNER_TEMP": "/test folder"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.stdout.splitlines() == ["viewer-check", *arguments]
    assert result.returncode == 17
