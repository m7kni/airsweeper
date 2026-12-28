"""Exercise the queue lookup and the final gate with invented GitHub responses."""

import json
import os
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest

from tests.test_ci_paths import classify

SHA = "a" * 40
REPO = "example/project"
MAIN = "refs/heads/main"
RUN = {
    "event": "merge_group",
    "path": ".github/workflows/ci.yml",
    "repository": {"full_name": REPO},
    "head_repository": {"full_name": REPO},
    "head_branch": "gh-readonly-queue/main/pr-1-abcdef",
    "head_sha": SHA,
    "status": "completed",
    "conclusion": "success",
}


def script(job: str) -> str:
    workflow = Path(".github/workflows/ci.yml").read_text()
    _, found, body = workflow.partition(f"\n  {job}:\n")
    assert found, f"missing CI job: {job}"
    lines = iter(body.splitlines())
    next(line for line in lines if line == "        run: |")
    block = []
    for line in lines:
        if line.strip() and not line.startswith("          "):
            break
        block.append(line)
    return dedent("\n".join(block))


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({}, True),
        ({"event": "pull_request"}, False),
        ({"path": ".github/workflows/other.yml"}, False),
        ({"repository": {"full_name": "other/project"}}, False),
        ({"head_repository": None}, False),
        ({"head_branch": "gh-readonly-queue/main-next/pr-1-abcdef"}, False),
        ({"head_sha": "b" * 40}, False),
        ({"status": "in_progress"}, False),
        ({"conclusion": "cancelled"}, False),
        ({"conclusion": "failure"}, False),
    ],
)
def test_queue_lookup(tmp_path: Path, change: dict, expected: bool) -> None:
    response = json.dumps({"workflow_runs": [RUN | change]})
    assert lookup(tmp_path, response) == (f"sha={SHA}" if expected else "")


@pytest.mark.parametrize(("response", "code"), [("{}", 0), ("not json", 0), ("[]", 0), ("", 1)])
def test_unknown_queue_result(tmp_path: Path, response: str, code: int) -> None:
    assert not lookup(tmp_path, response, code)


def lookup(tmp_path: Path, response: str, code: int = 0) -> str:
    gh = tmp_path / "gh"
    gh.write_text('#!/bin/sh\necho "$@" > request\nprintf %s "$RESPONSE"\nexit "$CODE"\n')
    gh.chmod(0o700)
    output = tmp_path / "output"
    output.touch()
    subprocess.run(
        [sys.executable, "-c", script("queue-proof")],
        cwd=tmp_path,
        env={
            "PATH": str(tmp_path),
            "RESPONSE": response,
            "CODE": str(code),
            "GITHUB_OUTPUT": str(output),
            "GITHUB_REPOSITORY": REPO,
            "GITHUB_SHA": SHA,
        },
        check=True,
        timeout=10,
    )
    request = (tmp_path / "request").read_text()
    assert f"repos/{REPO}/actions/workflows/ci.yml/runs" in request
    assert "event=merge_group" in request and f"head_sha={SHA}" in request
    return output.read_text().strip()


def gate(**changes: str) -> bool:
    env = {
        "GITHUB_SHA": SHA,
        "GITHUB_REF": MAIN,
        "EVENT": "push",
        "PROOF": f"success:{SHA}",
        "QUICK": "skipped",
        "TOOLS": "success",
        "RESULTS": "success success success success",
        "ORDINARY": "false:skipped",
        "DATABASE": "false:skipped",
        "BROWSER": "false:skipped",
        "IMAGE": "true:success",
        "BUILD": "false:skipped",
        "BENCH": "false:skipped",
        "ACTIONLINT": "skipped",
        "PRIVACY_SWEEP": "skipped",
        "DEPENDENCY_REVIEW": "skipped",
    }
    return not subprocess.run(
        ["bash", "-e", "-c", script("ci-success")],
        env={"PATH": os.defpath, **env, **changes},
        timeout=5,
        check=False,
    ).returncode


@pytest.mark.parametrize(
    ("event", "proof", "file", "run", "image", "release"),
    [
        ("push", f"success:{SHA}", "src/example.py", False, True, True),
        ("push", f"success:{SHA}", ".github/workflows/ci.yml", False, True, False),
        ("push", "success:", "src/example.py", True, True, True),
        ("push", f"failure:{SHA}", "src/example.py", True, True, True),
        ("merge_group", f"success:{SHA}", "docs/example.md", False, False, False),
        ("workflow_dispatch", "skipped:", "docs/example.md", True, True, False),
        ("pull_request", "skipped:", "src/example.py", True, True, False),
    ],
)
def test_queue_selection(
    tmp_path: Path, event: str, proof: str, file: str, run: bool, image: bool, release: bool
) -> None:
    selected = classify(tmp_path, (file,), event, proof=proof)
    for shard in ("ordinary", "database", "browser", "bench"):
        assert (shard in selected) == run
    assert ("image" in selected) == image
    assert ("release" in selected) == release


def test_queue_gate() -> None:
    assert gate()
    assert not gate(PROOF="success:")
    assert not gate(PROOF="success:" + "b" * 40)
    assert not gate(PROOF=f"failure:{SHA}")
    assert not gate(GITHUB_REF="refs/heads/other")
    assert not gate(EVENT="merge_group")
    assert not gate(EVENT="workflow_dispatch")
    assert not gate(TOOLS="skipped")
    assert not gate(IMAGE="false:skipped")
    assert not gate(BENCH="true:skipped")
    assert not gate(QUICK="failure")


def test_full_gate() -> None:
    full = dict.fromkeys(["ORDINARY", "DATABASE", "BROWSER", "BUILD", "BENCH"], "true:success")
    full.update(PROOF="success:", QUICK="success")
    assert gate(**full)
    for result in ("failure:", "cancelled:", "skipped:"):
        assert not gate(**(full | {"PROOF": result}))
    assert gate(**(full | {"EVENT": "merge_group", "PROOF": "skipped:"}))
    for key in ("ORDINARY", "DATABASE", "BROWSER", "IMAGE", "BUILD", "BENCH"):
        assert not gate(**(full | {key: "false:skipped"}))
    assert not gate(**(full | {"QUICK": "skipped"}))


@pytest.mark.parametrize("event", ["pull_request", "merge_group"])
def test_scoped_gate(event: str) -> None:
    extra = "success" if event == "pull_request" else "skipped"
    env = {
        "EVENT": event,
        "PROOF": "skipped:",
        "QUICK": "success",
        "TOOLS": "skipped",
        "IMAGE": "false:skipped",
        "ACTIONLINT": extra,
        "PRIVACY_SWEEP": extra,
        "DEPENDENCY_REVIEW": extra,
    }
    assert gate(**env)
    assert not gate(**(env | {"TOOLS": "failure"}))
    assert not gate(**(env | {"QUICK": "skipped"}))
    assert not gate(**(env | {"IMAGE": "false:success"}))
    assert not gate(**(env | {"DATABASE": ""}))
    selected = env | {"BROWSER": "true:success", "TOOLS": "success"}
    assert gate(**selected)
    assert not gate(**(selected | {"TOOLS": "skipped"}))
    for result in ("cancelled", "failure", "skipped"):
        for job in ("ORDINARY", "DATABASE", "BROWSER", "IMAGE", "BENCH", "BUILD"):
            assert not gate(**(selected | {job: "true:" + result}))
