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


def history_job(case: str) -> str:
    workflow = Path(".github/workflows/ci.yml").read_text()
    quick = workflow.split("\n  quick:\n")[1].split("\n  build:")[0]
    history = workflow.split("\n  history-scans:\n")[1].split("\n  secret-scan:")[0]
    # Resolve the shared step without requiring a YAML parser or just in pytest.
    anchor = quick.partition("      - &release-notes\n")[2].split("\n      - ")[0]
    history = history.replace("      - *release-notes", anchor)
    if case.startswith("quick"):
        job = quick.split("      - uses: rknightion/")[0]
        recipes = Path("justfile").read_text()
        scans = [
            dedent(recipes.split(f"\n{name}:\n")[1].split("\n\n")[0]) for name in ("hooks", "leak")
        ]
    else:
        job = history
        scans = []
    blocks = job.split("        run: |\n")[1:]
    steps = [dedent(block.split("\n      - ")[0]) for block in blocks]
    if scans:
        return "\n".join([*steps, *scans])
    return "\n".join([*steps[:-2], steps[-1 if case == "fork" else -2]])


@pytest.mark.parametrize(
    "case",
    [
        "repaired",
        "fork",
        "quick",
        "quick-absent",
        "absent",
        "empty",
        "missing",
        "lost-file",
        "invalid",
        "other",
        "unexpected",
        "message",
        "paths",
        "parents",
    ],
)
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
    if case.startswith("quick"):
        shutil.copytree("hooks", source / "hooks")
    git("add", ".")
    git("commit", "-m", "base")
    base = git("rev-parse", "HEAD")

    def publish(branch: str, name: str, content: bytes, change: str = "") -> None:
        git("switch", "--detach", base)
        if change == "parents":
            git("commit", "--allow-empty", "-m", "new parent")
        if change == "paths":
            (source / "extra").touch()
            git("add", "extra")
        (source / name).write_bytes(content)
        git("add", name)
        git("commit", "-m", "changed" if change == "message" else "generated")
        git("update-ref", f"refs/heads/{branch}", "HEAD")
        git("switch", "main")

    if case == "other":
        publish("other", "unrelated.md", b"\xff")
    normal = case in {"absent", "quick-absent", "empty"}
    if case == "empty":
        git("branch", BRANCH, base)
    elif not normal:
        publish(BRANCH, "release-notes.md", b"\xff" if case == "unexpected" else BROKEN)
    git("clone", str(source), str(checkout))
    if case == "missing":
        git("branch", "-D", BRANCH)
    elif case == "lost-file":
        git("switch", "--detach", base)
        git("commit", "--allow-empty", "-m", "generated")
        git("update-ref", f"refs/heads/{BRANCH}", "HEAD")
    elif not normal:
        publish(BRANCH, "release-notes.md", b"\xff" if case == "invalid" else FIXED, case)

    if case == "repaired":
        # A merge group must run the scanner from its trusted base.
        (checkout / "bin/leak-scan").write_text("raise SystemExit(42)\n")
    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", history_job(case)],
        cwd=checkout,
        env=env
        | {
            "EVENT": "merge_group",
            "BASE": base,
            "LEAK_TERMS": "fixture\tlit:invented-marker",
            "LEAK_SCAN_PUBLIC_ONLY": "1",
        },
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if normal:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "commits," in result.stdout
    elif case in {"repaired", "fork", "quick"}:
        assert result.returncode == 0, result.stdout + result.stderr
        assert git("rev-parse", f"origin/{BRANCH}", cwd=checkout) == git("rev-parse", BRANCH)
    else:
        assert result.returncode != 0
        if case == "other":
            assert "unrelated.md@" in result.stdout and "binary-not-allowed" in result.stdout
