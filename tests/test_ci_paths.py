"""Run CI's paths step on invented Git trees, including the first-parent PR diff."""

import os
import shutil
import subprocess
from pathlib import Path
from textwrap import dedent

import pytest

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml"
FULL = {"ordinary", "database", "browser", "bench", "image"}
SMOKE = FULL - {"browser"} | {"smoke"}
SCREEN = "src/airsweeper/viewer/static/screens/calls.css"
BENCH = "src/airsweeper/bench.py"


def for_event(event: str, paths: tuple[str, ...], expected: set[str]) -> set[str]:
    """Apply pull-request deferrals: bench and non-tool full browser shares run in the queue."""
    if event != "pull_request":
        return expected
    adjusted = expected - {"bench"}
    browser_tools = {
        "tools/viewer/check_calls.py",
        "tools/viewer/smoke.py",
        "tools/viewer/run.py",
        "tools/viewer/share.py",
        "tests/viewer/test_pointer.py",
        ".github/workflows/ci.yml",
        "tools/ci_scope.py",
        "justfile",
    }
    keep_browser = not paths or any(not p.isprintable() or p in browser_tools for p in paths)
    if "browser" in adjusted and not keep_browser:
        return (adjusted - {"browser"}) | {"smoke"}
    return adjusted


def classify(
    root: Path,
    paths: tuple[str, ...],
    event: str = "pull_request",
    *,
    modify: bool = False,
    base: str | None = None,
    proof: str = "skipped:",
    image_proof: str = "",
    full_browser: bool = False,
    previous: str | None = None,
    symlink: bool = False,
) -> set[str]:
    """Compare a deletion and additions, reading exactly the outputs consumed by CI."""
    step = WORKFLOW.read_text().split("- id: paths\n", 1)[1].split("run: |\n", 1)[1]
    block = []
    for line in step.splitlines():
        if line.strip() and not line.startswith("          "):
            break
        block.append(line)
    script = dedent("\n".join(block))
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
    if previous:
        commit()
        (root / previous).parent.mkdir(parents=True, exist_ok=True)
        (root / previous).write_text("previous entry")
        git("add", "--", previous)
    removed = root / paths[0] if paths and not modify else None
    if removed:
        removed.parent.mkdir(parents=True, exist_ok=True)
        removed.write_text("same content")
        git("add", "--", paths[0])
    for path in paths if modify else ():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text("old")
        git("add", "--", path)
    commit()
    if base is None:
        base = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=root, env=env, text=True, timeout=10
        ).strip()
    if removed:
        git("rm", "-q", "--", paths[0])
    for path in paths if modify else paths[1:]:
        added = root / path
        added.parent.mkdir(parents=True, exist_ok=True)
        if symlink:
            added.symlink_to("other")
        else:
            added.write_text("same content")
        git("add", "--", path)
    commit()
    (root / "tools").mkdir(exist_ok=True)
    shutil.copy(WORKFLOW.parents[2] / "tools/ci_scope.py", root / "tools")
    output = root / "output"
    subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=root,
        env={
            **env,
            "EVENT": event,
            "BASE": base,
            "BEFORE": "HEAD^1",
            "PROOF": proof,
            "IMAGE_PROOF": image_proof,
            "FULL_BROWSER": str(full_browser).lower(),
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_SHA": "a" * 40,
            "GITHUB_OUTPUT": str(output),
        },
        check=True,
        timeout=10,
    )
    flags = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert flags.keys() == FULL | {"release", "version"}
    mode = flags.pop("browser")
    assert mode in {"full", "smoke", "none"}
    if mode != "none":
        flags["browser" if mode == "full" else "smoke"] = "true"
    assert set(flags.values()) <= {"true", "false"}
    return {name for name, value in flags.items() if value == "true"}


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        ((BENCH,), FULL - {"database", "browser"}),
        (("README.md", "docs/guide.md"), FULL - {"database", "browser"}),
        ((SCREEN,), {"browser", "image"}),
        (("src/airsweeper/viewer/static/screens/calls.js",), {"browser", "database", "image"}),
        (("tests/test_bench.py",), {"ordinary"}),
        (("tests/viewer/test_export.py",), {"database"}),
        (("tests/viewer/test_static.py",), {"database"}),
        (("tests/viewer/test_signal.py",), FULL),
        (("tools/viewer/check_calls.py",), {"browser"}),
        (("docs/viewer/export.md",), {"database"}),
        (("docs/viewer/deploy.md",), {"image"}),
        (("docs/guide.md",), set()),
        ((BENCH, SCREEN), FULL - {"database"}),
        ((SCREEN, "tests/viewer/test_static.py"), {"browser", "database", "image"}),
        (("unknown", SCREEN), FULL),
        ((SCREEN, "uv.lock"), FULL),
        (("tests/shares.py",), FULL),
        (("src/airsweeper/viewer/static/app.js",), {"browser", "database", "image"}),
        (("src/airsweeper/viewer/static/screens/new.py",), FULL),
        (("docs/line\nbreak.md",), FULL),
        (("docs/telemetry.md",), {"ordinary"}),
        (("renovate.json",), set()),
        (("THIRD_PARTY.md",), {"image"}),
        (("tests/viewer/legacy_harvest.sql",), {"database"}),
        (("tools/viewer/smoke.py",), FULL),
        (("src/airsweeper/listen/speech_windows.py",), SMOKE - {"bench"}),
        (("src/airsweeper/listen_meters.py", "docs/guide.md"), SMOKE),
        (("src/airsweeper/viewer/new/file.py",), FULL),
        (("tests/viewer/data/servers.py",), FULL),
        (("tests/conftest.py",), FULL),
        (("tests/test_listen_sensors.py",), {"ordinary", "image"}),
        (("src/airsweeper/detectors/modes.py",), SMOKE),
        (("src/airsweeper/detectors/paging.py",), SMOKE),
        # Harvest imports widechirp, which uses the LoRa detector helpers.
        pytest.param(("src/airsweeper/detectors/lora.py",), SMOKE, id="widechirp_lora"),
        (("src/airsweeper/detectors/widechirp.py",), SMOKE),
        (("src/airsweeper/synth/alternation.py",), SMOKE),
        ((".github/workflows/ci.yml",), FULL),
        (("Dockerfile",), FULL),
        (("src/airsweeper/cli.py",), SMOKE),
        (("src/airsweeper/data/quality/tones.toml",), SMOKE),
        (("src/airsweeper/schema.sql",), FULL),
        (("src/airsweeper/unknown.py",), FULL),
        (("src/airsweeper/cli.py", SCREEN), FULL),
        (("src/airsweeper/cli.py", "tests/test_telemetry.py"), SMOKE),
        (("src/airsweeper/cli.py", "src/airsweeper/listen_store.py"), FULL),
        ((), FULL),
    ],
)
@pytest.mark.parametrize("event", ["pull_request", "merge_group"])
def test_ci_paths(tmp_path: Path, event: str, paths: tuple[str, ...], expected: set[str]) -> None:
    assert classify(tmp_path, paths, event) == for_event(event, paths, expected)


@pytest.mark.parametrize("event", ["push", "workflow_dispatch", "schedule", "unknown"])
def test_ci_paths_full_gate(tmp_path: Path, event: str) -> None:
    assert classify(tmp_path, (BENCH,), event) == (FULL | {"release"} if event == "push" else FULL)


@pytest.mark.parametrize("event", ["pull_request", "merge_group"])
@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        # Meter reader, viewer search state, browser visits and mesh reader.
        (("src/airsweeper/listen_meters.py", "tests/test_listen_meters.py"), {"ordinary", "image"}),
        (
            (
                "src/airsweeper/viewer/query/match.py",
                "src/airsweeper/viewer/query/search.py",
                "src/airsweeper/viewer/refresh/search_items.py",
                "tests/viewer/test_search_state.py",
            ),
            FULL - {"bench"},
        ),
        (("tools/viewer/check_calls.py",), {"browser"}),
        (("tests/test_listen_sensors.py",), {"ordinary", "image"}),
        (("src/airsweeper/listen_sensors.py",), SMOKE),
        (("src/airsweeper/listen_home.py",), SMOKE),
        (("src/airsweeper/listen_bursts.py",), SMOKE),
        (("src/airsweeper/listen_fields.py",), SMOKE),
        (("src/airsweeper/listen_mpt.py",), SMOKE),
        (("src/airsweeper/listen_srd.py",), SMOKE),
        (("src/airsweeper/listen_tones.py",), SMOKE),
        (("src/airsweeper/detectors/cc50.py",), SMOKE),
        (("src/airsweeper/detectors/sensors.py",), SMOKE),
        # The command now imports these readers through the offline adapters.
        pytest.param(("src/airsweeper/listen_acars.py",), SMOKE - {"bench"}, id="apps-acars"),
        pytest.param(("src/airsweeper/listen_mesh.py",), SMOKE - {"bench"}, id="soft-mesh"),
        pytest.param(("src/airsweeper/lora_body.py",), SMOKE, id="soft-body"),
        pytest.param(("src/airsweeper/lorawan.py",), SMOKE, id="soft-header"),
        (
            (
                "src/airsweeper/listen_mesh.py",
                "src/airsweeper/lora_body.py",
                "src/airsweeper/lorawan.py",
                "tests/test_listen_mesh.py",
            ),
            SMOKE,
        ),
        (
            ("src/airsweeper/live/dsp.py", "tests/live/test_dsp.py"),
            SMOKE - {"bench"},
        ),
        (
            ("src/airsweeper/listen/openvino_speech.py", "tests/test_openvino_speech.py"),
            {"ordinary", "database", "image"},
        ),
        (
            ("src/airsweeper/harvest/checkpoint.py", "tests/test_harvest_checkpoint.py"),
            SMOKE - {"bench"},
        ),
        (
            (
                "docs/telemetry.md",
                "docs/job-dashboard.md",
                "deploy/airsweeper-jobs.json",
                "tests/test_job_dashboard.py",
                "tests/test_telemetry.py",
            ),
            {"ordinary"},
        ),
        pytest.param(("docs/decoders.md",), {"ordinary"}, id="generated-decoder-page"),
        (("src/airsweeper/listen_store.py",), FULL - {"bench"}),
        (("src/airsweeper/listen_fill.sql",), FULL - {"bench"}),
        (
            (
                "src/airsweeper/detectors/tones.py",
                "tests/detectors/test_tones.py",
                "tests/test_listen_tetra.py",
            ),
            SMOKE,
        ),
        pytest.param(("src/airsweeper/detectors/cellular.py",), SMOKE, id="station-cellular"),
        pytest.param(
            ("src/airsweeper/detectors/ofdm.py", "tests/detectors/test_ofdm.py"),
            SMOKE,
            id="station-ofdm",
        ),
    ],
)
def test_scope_of_changes(
    tmp_path: Path, event: str, paths: tuple[str, ...], expected: set[str]
) -> None:
    assert classify(tmp_path, paths, event, modify=True) == for_event(event, paths, expected)


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        ((SCREEN,), {"smoke", "image"}),
        ((SCREEN, "tools/viewer/check_calls.py"), {"browser", "image"}),
        (("tools/viewer/run.py",), FULL - {"bench"}),
        (("tools/viewer/share.py",), FULL - {"bench"}),
        (("tests/viewer/test_pointer.py",), {"database", "browser"}),
        (("tools/ci_scope.py",), FULL - {"bench"}),
        (("justfile",), FULL - {"bench"}),
    ],
)
def test_pr_browser_tool_selection(
    tmp_path: Path, paths: tuple[str, ...], expected: set[str]
) -> None:
    assert classify(tmp_path, paths, "pull_request", modify=True) == expected


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        ((SCREEN,), {"browser", "image"}),
        (("src/airsweeper/cli.py",), FULL - {"bench"}),
        (("docs/guide.md",), {"browser"}),
    ],
)
def test_pr_full_browser_opt_in(tmp_path: Path, paths: tuple[str, ...], expected: set[str]) -> None:
    assert classify(tmp_path, paths, "pull_request", full_browser=True) == expected


@pytest.mark.parametrize("base", ["", "b" * 40])
def test_missing_or_wrong_queue_parent(tmp_path: Path, base: str) -> None:
    assert classify(tmp_path, (SCREEN,), "merge_group", base=base) == FULL


def test_queue_entry_only_owns_its_delta(tmp_path: Path) -> None:
    first = tmp_path / "first"
    next_entry = tmp_path / "next"
    rebuilt = tmp_path / "rebuilt"
    for tree in (first, next_entry, rebuilt):
        tree.mkdir()
    assert classify(first, (SCREEN,), "merge_group", modify=True) == {
        "browser",
        "image",
    }
    docs = ("docs/guide.md",)
    assert classify(next_entry, docs, "merge_group", previous=SCREEN, modify=True) == set()
    assert classify(rebuilt, docs, "merge_group", modify=True) == set()


def test_symlink_in_package(tmp_path: Path) -> None:
    paths = ("docs/guide.md", SCREEN)
    assert classify(tmp_path, paths, "merge_group", symlink=True) == FULL
