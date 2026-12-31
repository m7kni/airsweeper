"""Run the history job offline between the two release notes writes."""

import os
import shutil
import subprocess
from pathlib import Path
from textwrap import dedent

import pytest

BRANCH = "release-please--branches--main--release-notes"
BROKEN = b"### \xa0 BREAKING CHANGES\n"
FIXED = "### ⚠ BREAKING CHANGES\n".encode()


def history_job(fork: bool) -> str:
    workflow = Path(".github/workflows/ci.yml").read_text()
    job = workflow.split("\n  history-scans:\n")[1].split("\n  secret-scan:")[0]
    blocks = job.split("        run: |\n")[1:]
    steps = [dedent(block.split("\n      - ")[0]) for block in blocks]
    return "\n".join([*steps[:-2], steps[-1 if fork else -2]])


@pytest.mark.parametrize("case", ["repaired", "fork", "missing", "invalid", "other", "unexpected"])
def test_history_notes(tmp_path: Path, case: str) -> None:
    source = tmp_path / "source"
    checkout = tmp_path / "checkout"
    env = {
        "HOME": str(tmp_path),
        "PATH": os.environ["PATH"],
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ALLOW_PROTOCOL": "file",
    }

    def git(*args: str, cwd: Path = source) -> str:
        return subprocess.check_output(
            ["git", *args], cwd=cwd, env=env, text=True, timeout=10
        ).strip()

    source.mkdir()
    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture")
    (source / "bin").mkdir()
    for path in ("bin/leak-scan", "leak-patterns.public.txt"):
        shutil.copy(path, source / path)
    git("add", ".")
    git("commit", "-m", "base")
    base = git("rev-parse", "HEAD")

    def publish(branch: str, name: str, content: bytes) -> None:
        git("switch", "--detach", base)
        (source / name).write_bytes(content)
        git("add", name)
        git("commit", "-m", "generated")
        git("update-ref", f"refs/heads/{branch}", "HEAD")
        git("switch", "main")

    if case == "other":
        publish("other", "unrelated.md", b"\xff")
    publish(BRANCH, "release-notes.md", b"\xff" if case == "unexpected" else BROKEN)
    git("clone", str(source), str(checkout))
    if case == "missing":
        git("branch", "-D", BRANCH)
    else:
        publish(BRANCH, "release-notes.md", b"\xff" if case == "invalid" else FIXED)

    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", history_job(case == "fork")],
        cwd=checkout,
        env=env
        | {"EVENT": "merge_group", "BASE": base, "LEAK_TERMS": "fixture\tlit:invented-marker"},
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if case in {"repaired", "fork"}:
        assert result.returncode == 0, result.stdout + result.stderr
        assert git("rev-parse", f"origin/{BRANCH}", cwd=checkout) == git("rev-parse", BRANCH)
    else:
        assert result.returncode != 0
        if case == "other":
            assert "unrelated.md@" in result.stdout and "binary-not-allowed" in result.stdout
