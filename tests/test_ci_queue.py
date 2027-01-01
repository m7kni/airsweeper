"""Exercise the queue lookup and the final gate with invented GitHub responses."""

import json
import os
import runpy
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest

from tests.test_ci_paths import FULL, classify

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


def lookup(
    tmp_path: Path, response: str, code: int = 0, event: str = "push", jobs: str = ""
) -> str:
    gh = tmp_path / "gh"
    gh.write_text(
        '#!/bin/sh\ncase "$2" in\n'
        f'  repos/{REPO}/actions/runs/42/attempts/2/jobs\\?per_page=100) printf %s "$JOBS" ;;\n'
        '  *) echo "$@" > request; printf %s "$RESPONSE"; exit "$CODE" ;;\nesac\n'
    )
    gh.chmod(0o700)
    output = tmp_path / "output"
    output.touch()
    subprocess.run(
        [sys.executable, "-c", script("queue-proof")],
        cwd=tmp_path,
        env={
            "PATH": str(tmp_path),
            "RESPONSE": response,
            "JOBS": jobs,
            "GITHUB_REF": MAIN,
            "CODE": str(code),
            "GITHUB_OUTPUT": str(output),
            "GITHUB_REPOSITORY": REPO,
            "GITHUB_EVENT_NAME": event,
            "GITHUB_SHA": SHA,
        },
        check=True,
        timeout=10,
    )
    request = (tmp_path / "request").read_text()
    assert f"repos/{REPO}/actions/workflows/ci.yml/runs" in request
    want = "schedule" if event == "schedule" else "merge_group"
    assert f"event={want}" in request and f"head_sha={SHA}" in request
    return output.read_text().strip()


def native_jobs() -> list[dict]:
    passed = {"status": "completed", "conclusion": "success"}
    job = passed | {"head_sha": SHA, "run_id": 42, "run_attempt": 2}
    check = passed | {"name": "Test the native image"}
    cluster = passed | {"name": "Check shared harvest recovery"}
    return [
        job | {"name": "image (amd64)", "labels": ["ubuntu-latest"], "steps": [check]},
        job | {"name": "image (arm64)", "labels": ["ubuntu-24.04-arm"], "steps": [check, cluster]},
    ]


def queue_images(tmp_path: Path, jobs: list[dict], count: int = 2) -> dict[str, str]:
    run = RUN | {"id": 42, "run_attempt": 2}
    output = lookup(
        tmp_path,
        json.dumps({"total_count": 1, "workflow_runs": [run]}),
        jobs=json.dumps({"total_count": count, "jobs": jobs}),
    )
    (tmp_path / "output").unlink()
    return dict(line.split("=", 1) for line in output.splitlines())


def test_reuse_native_images(tmp_path: Path) -> None:
    output = queue_images(tmp_path, native_jobs())
    proof = "success:" + output["sha"]
    images = output.get("images", "")
    selected = classify(tmp_path, ("src/example.py",), "push", proof=proof, image_proof=images)
    assert selected == {"release"}
    assert images == SHA
    assert gate(PROOF=proof, IMAGE_PROOF=images, IMAGE="false:skipped")


@pytest.mark.parametrize(
    "change",
    [
        {"run_id": 43},
        {"run_attempt": 1},
        {"head_sha": "b" * 40},
        {"labels": ["ubuntu-latest"]},
        {"name": "image (amd64)"},
        {"status": "in_progress"},
        {"conclusion": "skipped"},
        {"conclusion": "cancelled"},
        {"conclusion": "failure"},
    ],
)
def test_image_job_mismatch(tmp_path: Path, change: dict) -> None:
    jobs = native_jobs()
    jobs[1].update(change)
    assert queue_images(tmp_path, jobs) == {"sha": SHA}


def test_incomplete_native_checks(tmp_path: Path) -> None:
    jobs = native_jobs()
    assert queue_images(tmp_path, [], 0) == {"sha": SHA}
    assert queue_images(tmp_path, jobs[:1], 1) == {"sha": SHA}
    assert queue_images(tmp_path, jobs, 3) == {"sha": SHA}
    assert queue_images(tmp_path, jobs + jobs[:1], 3) == {"sha": SHA}
    jobs[1]["steps"][1]["conclusion"] = "skipped"
    assert queue_images(tmp_path, jobs) == {"sha": SHA}
    jobs = native_jobs()
    jobs[0]["steps"] = []
    assert queue_images(tmp_path, jobs) == {"sha": SHA}


def test_uncertain_image_proof(tmp_path: Path) -> None:
    run = RUN | {"id": 42, "run_attempt": 2}
    response = json.dumps({"total_count": 1, "workflow_runs": [run]})
    assert lookup(tmp_path, response, jobs="not json") == f"sha={SHA}"
    (tmp_path / "output").unlink()
    ambiguous = json.dumps({"total_count": 2, "workflow_runs": [run, run]})
    jobs = json.dumps({"total_count": 2, "jobs": native_jobs()})
    assert lookup(tmp_path, ambiguous, jobs=jobs) == f"sha={SHA}"


def test_empty_push_keeps_images(tmp_path: Path) -> None:
    assert classify(tmp_path, (), "push", proof=f"success:{SHA}", image_proof=SHA) == {"image"}
    assert gate(IMAGE_PROOF=SHA, IMAGE="true:success")


def test_independent_image_gate(tmp_path: Path) -> None:
    skip = {"IMAGE_PROOF": SHA, "IMAGE": "false:skipped"}
    assert not gate(**skip, VERSION="true")
    assert not gate(**skip, PROOF="success:")
    assert not gate(**skip, GITHUB_REF="refs/heads/other")
    assert not gate(IMAGE_PROOF="b" * 40, IMAGE="false:skipped")
    assert not gate(IMAGE_PROOF=SHA, IMAGE="false:cancelled")
    assert not gate(IMAGE_PROOF=SHA, IMAGE="true:failure")
    assert classify(
        tmp_path,
        (".release-please-manifest.json",),
        "push",
        proof=f"success:{SHA}",
        image_proof=SHA,
    ) == FULL | {"version", "release"}


def gate(**changes: str) -> bool:
    env = {
        "GITHUB_SHA": SHA,
        "GITHUB_REF": MAIN,
        "EVENT": "push",
        "PROOF": f"success:{SHA}",
        "QUICK": "skipped",
        "TOOLS": "skipped",
        "RESULTS": "success success success",
        "ORDINARY": "false:skipped",
        "DATABASE": "false:skipped",
        "BROWSER": "none:skipped:skipped",
        "VERSION": "false",
        "FULL_BROWSER": "false",
        "IMAGE": "true:success",
        "BUILD": "false:skipped",
        "BENCH": "false:skipped:skipped",
        "BENCH_FAMILIES": "",
        "PR_METADATA": "skipped",
        "ZIZMOR": "success",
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
    for shard in ("ordinary", "database"):
        assert (shard in selected) == run
    # Ordinary pull requests run browser smoke; the queue runs every browser share.
    pr_ordinary = event == "pull_request" and file == "src/example.py"
    assert ("browser" in selected) == (run and not pr_ordinary)
    assert ("smoke" in selected) == pr_ordinary
    assert ("bench" in selected) == (run and event != "pull_request")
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
    assert not gate(TOOLS="success")
    assert not gate(IMAGE="false:skipped")
    assert not gate(BENCH="true:skipped:skipped")
    assert not gate(BENCH="true:skipped:success", BENCH_FAMILIES="lora")
    assert not gate(QUICK="failure")
    assert not gate(QUICK="cancelled")
    assert not gate(QUICK="success")


def test_full_gate() -> None:
    full = dict.fromkeys(["ORDINARY", "DATABASE", "BUILD"], "true:success")
    full.update(
        PROOF="success:",
        QUICK="success",
        TOOLS="success",
        BROWSER="full:success:skipped",
        BENCH="true:success:skipped",
        BENCH_FAMILIES="",
    )
    assert gate(**full)
    assert gate(**(full | {"EVENT": "schedule"}))
    assert gate(**(full | {"VERSION": "true", "PROOF": f"success:{SHA}"}))
    assert not gate(VERSION="true")
    assert not gate(**(full | {"BROWSER": "smoke:skipped:success"}))
    assert not gate(**(full | {"EVENT": "schedule", "BROWSER": "none:skipped:skipped"}))
    assert not gate(**(full | {"BENCH": "true:skipped:success", "BENCH_FAMILIES": "lora"}))
    for result in ("failure:", "cancelled:", "skipped:"):
        assert not gate(**(full | {"PROOF": result}))
    assert gate(**(full | {"EVENT": "merge_group", "PROOF": "skipped:"}))
    assert gate(
        **(
            full
            | {
                "EVENT": "merge_group",
                "PROOF": "skipped:",
                "BENCH": "true:skipped:success",
                "BENCH_FAMILIES": "lora,widechirp",
            }
        )
    )
    assert not gate(
        **(
            full
            | {
                "EVENT": "merge_group",
                "PROOF": "skipped:",
                "BENCH": "true:success:skipped",
                "BENCH_FAMILIES": "lora",
            }
        )
    )
    assert not gate(
        **(
            full
            | {
                "EVENT": "merge_group",
                "PROOF": "skipped:",
                "BENCH": "true:skipped:success",
                "BENCH_FAMILIES": "bad;cmd",
            }
        )
    )
    for key in ("ORDINARY", "DATABASE", "IMAGE", "BUILD"):
        assert not gate(**(full | {key: "false:skipped"}))
    assert not gate(**(full | {"BROWSER": "none:skipped:skipped"}))
    assert not gate(**(full | {"BENCH": "false:skipped:skipped"}))
    for result in ("skipped", "failure", "cancelled"):
        assert not gate(**(full | {"QUICK": result}))


@pytest.mark.parametrize("event", ["pull_request", "merge_group"])
def test_scoped_gate(event: str) -> None:
    extra = "success" if event == "pull_request" else "skipped"
    env = {
        "EVENT": event,
        "PROOF": "skipped:",
        "QUICK": "success",
        "TOOLS": "skipped",
        "IMAGE": "false:skipped",
        "PR_METADATA": extra,
        "ZIZMOR": "skipped" if event == "pull_request" else "success",
    }
    assert gate(**env)
    assert not gate(**(env | {"TOOLS": "failure"}))
    for result in ("skipped", "failure", "cancelled"):
        assert not gate(**(env | {"QUICK": result}))
    assert not gate(**(env | {"IMAGE": "false:success"}))
    assert not gate(**(env | {"DATABASE": ""}))
    selected = env | {"BROWSER": "full:success:skipped", "TOOLS": "success"}
    assert gate(**selected)
    assert gate(**(selected | {"BROWSER": "smoke:skipped:success"}))
    for result in ("skipped", "cancelled", "failure"):
        assert not gate(**(selected | {"BROWSER": f"smoke:skipped:{result}"}))
        assert not gate(**(selected | {"BROWSER": f"full:{result}:skipped"}))
    for mismatch in ("full:skipped:success", "smoke:success:skipped", "none:success:skipped", ""):
        assert not gate(**(selected | {"BROWSER": mismatch}))
    assert not gate(**(selected | {"TOOLS": "skipped"}))
    assert gate(**(selected | {"FULL_BROWSER": "true", "BROWSER": "full:success:skipped"}))
    for bad in (
        "smoke:skipped:success",
        "none:skipped:skipped",
        "full:skipped:skipped",
        "full:cancelled:skipped",
        "full:failure:skipped",
    ):
        assert not gate(**(selected | {"FULL_BROWSER": "true", "BROWSER": bad}))
    for bad_flag in ("", "invalid"):
        assert not gate(**(selected | {"FULL_BROWSER": bad_flag}))
    for result in ("cancelled", "failure", "skipped"):
        for job in ("ORDINARY", "DATABASE", "IMAGE", "BUILD"):
            assert not gate(**(selected | {job: "true:" + result}))
        assert not gate(**(selected | {"BENCH": f"true:{result}:skipped"}))


@pytest.mark.parametrize(
    ("change", "proved"),
    [
        ({}, True),
        ({"head_sha": "b" * 40}, False),
        ({"head_branch": "other"}, False),
        ({"event": "push"}, False),
        ({"conclusion": "failure"}, False),
    ],
)
def test_schedule_proof(tmp_path: Path, change: dict, proved: bool) -> None:
    run = RUN | {"event": "schedule", "head_branch": "main"} | change
    proof = lookup(tmp_path, json.dumps({"workflow_runs": [run]}), event="schedule")
    assert proof == (f"sha={SHA}" if proved else "")


def test_unchanged_schedule(tmp_path: Path) -> None:
    proof = f"success:{SHA}"
    assert classify(tmp_path, ("docs/guide.md",), "schedule", proof=proof) == set()
    skipped = {
        "EVENT": "schedule",
        "QUICK": "success",
        "TOOLS": "skipped",
        "IMAGE": "false:skipped",
    }
    assert gate(**skipped)
    assert not gate(**skipped, PROOF="success:")
    assert not gate(**skipped, PROOF="success:" + "b" * 40)


def test_release_requires_full_gate_even_after_queue_success(tmp_path: Path) -> None:
    actual = classify(tmp_path, (".release-please-manifest.json",), "push", proof=f"success:{SHA}")
    assert actual == FULL | {"version", "release"}


@pytest.mark.parametrize(
    ("answer", "stale"),
    [
        ("current", False),
        ("missing", True),
        ("changed", True),
        ("no-main", False),
        ("network", False),
        ("timeout", False),
        ("malformed", False),
    ],
)
def test_expensive_job_only_stops_on_confirmed_stale_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str, stale: bool
) -> None:
    ref = "refs/heads/gh-readonly-queue/main/pr-1-abcdef"
    for key, value in {
        "QUEUE_REF": ref,
        "QUEUE_SHA": SHA,
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_SERVER_URL": "https://example.invalid",
    }.items():
        monkeypatch.setenv(key, value)

    def remote(args: list[str], timeout: int, text: bool) -> str:
        assert args == [
            "git",
            "ls-remote",
            "--refs",
            f"https://example.invalid/{REPO}.git",
            MAIN,
            ref,
        ]
        assert 0 < timeout <= 10 and text
        if answer == "timeout":
            raise subprocess.TimeoutExpired(args, timeout)
        if answer == "network":
            raise subprocess.CalledProcessError(128, args)
        main = f"{'b' * 40}\t{MAIN}\n"
        if answer == "missing":
            return main
        if answer == "no-main":
            return f"{'c' * 40}\t{ref}\n"
        if answer == "malformed":
            return main + "invalid response\n"
        return main + f"{SHA if answer == 'current' else 'c' * 40}\t{ref}\n"

    monkeypatch.setattr(subprocess, "check_output", remote)
    step = tmp_path / "queue.py"
    step.write_text(script("check"))
    if stale:
        with pytest.raises(SystemExit) as stopped:
            runpy.run_path(str(step))
        assert stopped.value.code not in (None, 0)
    else:
        runpy.run_path(str(step))


def test_quick_runs_as_sibling_job_gated_by_ci_success() -> None:
    workflow = Path(".github/workflows/ci.yml").read_text()
    _, found_quick, quick_body = workflow.partition("\n  quick:\n")
    assert found_quick, "missing quick job"
    quick_header = quick_body.split("\n    steps:\n", 1)[0]
    assert "    needs: changes\n" in quick_header
    _, found_gate, gate_body = workflow.partition("\n  ci-success:\n")
    assert found_gate, "missing ci-success job"
    assert "quick," in gate_body.split("\n    steps:\n", 1)[0]
    assert "QUICK: ${{ needs.quick.result }}" in gate_body
    _, found_changes, changes_body = workflow.partition("\n  changes:\n")
    assert found_changes, "missing changes job"
    assert "quick:" not in changes_body.split("\n  quick:\n", 1)[0]
