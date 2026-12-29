"""Run the focused browser step with a stand-in for the Playwright command."""

import os
import subprocess
from pathlib import Path
from textwrap import dedent

import pytest


@pytest.mark.parametrize("browser", ["chromium", "webkit"])
@pytest.mark.parametrize("missing", ["", "dark keyboard"])
def test_browser_proof(browser: str, missing: str) -> None:
    workflow = Path(".github/workflows/red-proof.yml").read_text()
    step = workflow.split("- name: Run selected browser check", 1)[1]
    script = dedent(step.split("run: |\n", 1)[1].split("\n      - name:", 1)[0])
    # Report the chosen engine independently of whether all four paths succeeded.
    stub = """
    uv() {
        echo "$@" >&2
        for item in "light check" "light keyboard" "dark check" "dark keyboard"; do
            if [[ "$item" != "$MISSING" ]]; then echo "passed  selection $item"; fi
        done
        echo "0 of 4 runs failed"
    }
    """
    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", stub + script],
        env=os.environ
        | {"PROOF_PATTERN": "selection", "PROOF_BROWSER": browser, "MISSING": missing},
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )
    command = result.stderr.split()
    engine = command[command.index("--browser") + 1] if "--browser" in command else "chromium"
    assert engine == browser, "proof ran the wrong browser"
    assert "selection" in command
    assert (result.returncode == 0) == (not missing)
