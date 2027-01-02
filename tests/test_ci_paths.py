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
    """Apply pull-request and merge-queue deferrals."""
    adjusted = set(expected)
    if event == "pull_request":
        adjusted.discard("bench")
    image_tests = {"tests/image_paging.py"}
    package = ("src/airsweeper/", "docs/guide.md", "tests/", "deploy/airsweeper-", "docs/telemetry")
    keep_image = not paths or any(
        not p.startswith(package) or (event == "merge_group" and p in image_tests) for p in paths
    )
    if not keep_image:
        adjusted.discard("image")
    browser_tools = {
        "tools/viewer/smoke.py",
        "tools/viewer/run.py",
        "tools/viewer/share.py",
        "tools/viewer/audit.py",
        "tests/viewer/test_pointer.py",
        ".github/workflows/ci.yml",
        "tools/ci_scope.py",
        "justfile",
    }
    queue_browser_tests = {
        "tests/viewer/test_pointer.py",
        "tests/viewer/conftest.py",
        "tests/viewer/contract.py",
        "tests/viewer/data/servers.py",
    }
    if event == "pull_request":
        keep_browser = not paths or any(not p.isprintable() or p in browser_tools for p in paths)
    else:
        keep_browser = not paths or any(
            not p.isprintable()
            or p in browser_tools
            or p in queue_browser_tests
            or p.startswith(("src/airsweeper/viewer/static/", "tools/viewer/"))
            or (not p.startswith(("src/airsweeper/", "tests/")) and p not in {"docs/guide.md"})
            for p in paths
        )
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
    if not (root / ".dockerignore").exists():
        shutil.copy(WORKFLOW.parents[2] / ".dockerignore", root)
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
    assert flags.keys() == FULL | {"release", "version", "bench_families", "browser_checks"}
    flags.pop("bench_families")
    flags.pop("browser_checks")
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
        (("README.md", "docs/guide.md"), {"ordinary", "image"}),
        ((SCREEN,), {"browser", "image"}),
        (("src/airsweeper/viewer/static/screens/calls.js",), {"browser", "database", "image"}),
        (("tests/test_bench.py",), {"ordinary"}),
        (("tests/viewer/test_export.py",), {"database"}),
        (("tests/viewer/test_static.py",), {"database"}),
        (("tests/viewer/test_identity_schemes.py",), {"ordinary"}),
        (("tests/viewer/test_signal.py",), {"database"}),
        (("tools/viewer/check_calls.py",), {"browser"}),
        (("tools/check_recording_calls.py",), set()),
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
        (("THIRD_PARTY.md",), {"ordinary", "image"}),
        (("deploy/decoder-sources/notices/GPL-3.0",), {"ordinary"}),
        (("deploy/speech/runtime.lock",), {"ordinary"}),
        (("deploy/cluster/compose.yml",), {"ordinary", "image"}),
        (("deploy/upstream/init.sql",), {"ordinary", "database", "image"}),
        (("tools/decoder_sources.py", "tests/test_decoder_sources.py"), {"ordinary"}),
        (("tools/decoder-fixture/run",), {"ordinary", "image"}),
        pytest.param(
            ("tools/decoder_samples.py",), {"ordinary", "image"}, id="offline-decoder-samples"
        ),
        (("tools/unknown.py",), FULL),
        ((".github/workflows/release-please.yml",), {"ordinary"}),
        (("tests/viewer/rolling.py",), {"database"}),
        (("tests/viewer/legacy_harvest.sql",), {"database"}),
        (("tools/viewer/smoke.py",), {"browser"}),
        (("src/airsweeper/listen/speech_windows.py",), SMOKE - {"bench"}),
        (("src/airsweeper/listen_meters.py", "docs/guide.md"), SMOKE),
        (("src/airsweeper/viewer/new/file.py",), FULL),
        (
            ("src/airsweeper/viewer/static/core/names.js",),
            {"ordinary", "database", "browser", "image"},
        ),
        (("tests/viewer/data/servers.py",), FULL - {"bench"}),
        (("tests/viewer/data/workbench.py",), {"database", "browser"}),
        (("tests/conftest.py",), FULL),
        (("tests/test_listen_sensors.py",), {"ordinary", "image"}),
        (("src/airsweeper/detectors/modes.py",), SMOKE),
        (("src/airsweeper/detectors/paging.py",), SMOKE),
        # Harvest imports widechirp, which uses the LoRa detector helpers.
        pytest.param(("src/airsweeper/detectors/lora.py",), SMOKE, id="widechirp_lora"),
        (("src/airsweeper/detectors/widechirp.py",), SMOKE),
        (("src/airsweeper/synth/alternation.py",), SMOKE),
        ((".github/workflows/ci.yml",), FULL),
        (("Dockerfile",), FULL - {"database", "browser"}),
        (("src/airsweeper/cli.py",), SMOKE),
        (("src/airsweeper/data/quality/tones.toml",), SMOKE),
        (("src/airsweeper/schema.sql",), FULL),
        (("src/airsweeper/unknown.py",), SMOKE),
        (("docs/guide.md", "src/airsweeper/new_command.py"), SMOKE - {"bench"}),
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
        # The offline replay integration in the database job uses the meter reader.
        pytest.param(
            ("src/airsweeper/listen_meters.py", "tests/test_listen_meters.py"),
            {"ordinary", "database", "image"},
            id="meter-replay",
        ),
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
        (("src/airsweeper/listen_bursts.py",), SMOKE - {"bench"}),
        (("src/airsweeper/listen_fields.py",), SMOKE - {"bench"}),
        (("src/airsweeper/listen_mpt.py",), SMOKE),
        (("src/airsweeper/listen_srd.py",), SMOKE),
        (("src/airsweeper/listen_tones.py",), SMOKE),
        (("tools/reference_iq.py",), {"ordinary"}),
        (("src/airsweeper/detectors/cc50.py",), SMOKE),
        (("src/airsweeper/detectors/sensors.py",), SMOKE),
        # The command now imports these readers through the offline adapters.
        pytest.param(("src/airsweeper/listen_acars.py",), SMOKE - {"bench"}, id="apps-acars"),
        pytest.param(("src/airsweeper/listen_mesh.py",), SMOKE - {"bench"}, id="soft-mesh"),
        pytest.param(("src/airsweeper/lora_body.py",), SMOKE - {"bench"}, id="soft-body"),
        pytest.param(("src/airsweeper/lorawan.py",), SMOKE - {"bench"}, id="soft-header"),
        (
            (
                "src/airsweeper/listen_mesh.py",
                "src/airsweeper/lora_body.py",
                "src/airsweeper/lorawan.py",
                "tests/test_listen_mesh.py",
            ),
            SMOKE - {"bench"},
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
        pytest.param(
            ("src/airsweeper/listen_802154.py",),
            {"ordinary", "image", "database", "smoke"},
            id="reader-802154",
        ),
        pytest.param(("src/airsweeper/listen_ble.py",), {"ordinary", "image"}, id="reader-ble"),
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
        ((SCREEN,), {"smoke"}),
        ((SCREEN, "Dockerfile"), {"ordinary", "smoke", "image"}),
        ((SCREEN, "tools/viewer/check_calls.py"), {"smoke"}),
        (("tools/viewer/run.py",), {"database", "browser"}),
        (("tools/viewer/share.py",), {"database", "browser"}),
        (("tools/viewer/smoke.py",), {"browser"}),
        (("tools/viewer/audit.py",), {"database", "browser"}),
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
    ("event", "paths", "expected_browser", "expected_checks"),
    [
        ("pull_request", (SCREEN, "tools/viewer/check_calls.py"), "smoke", "calls"),
        (
            "pull_request",
            ("tools/viewer/check_calls.py", "tools/viewer/check_trunked.py"),
            "smoke",
            "calls,trunked",
        ),
        (
            "pull_request",
            ("src/airsweeper/viewer/static/screens/trunked.js",),
            "smoke",
            "table_downloads,trunked",
        ),
        (
            "pull_request",
            ("src/airsweeper/viewer/static/screens/messages.js",),
            "smoke",
            "messages,report_pictures",
        ),
        (
            "pull_request",
            ("src/airsweeper/viewer/static/screens/packets.js",),
            "smoke",
            "packet_diff,packet_export,protocol_cards",
        ),
        (
            "pull_request",
            (
                "src/airsweeper/viewer/static/screens/calls.js",
                "src/airsweeper/viewer/static/screens/packets.js",
                "src/airsweeper/viewer/static/screens/messages.js",
            ),
            "full",
            "",
        ),
        (
            "merge_group",
            ("src/airsweeper/viewer/static/screens/trunked.js",),
            "full",
            "",
        ),
        (
            "pull_request",
            tuple(f"tools/viewer/check_s{i}.py" for i in range(7)),
            "full",
            "",
        ),
        ("merge_group", (SCREEN, "tools/viewer/check_calls.py"), "full", ""),
        ("pull_request", ("tools/viewer/run.py", "tools/viewer/check_calls.py"), "full", ""),
    ],
)
def test_pr_changed_browser_checks_output(
    tmp_path: Path,
    event: str,
    paths: tuple[str, ...],
    expected_browser: str,
    expected_checks: str,
) -> None:
    """PR edits to individual check_*.py files run beside viewer-smoke; >6 or merge_group runs full."""
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}
    commit = ["-c", "user.name=test", "-c", "user.email=test.invalid", "commit", "-qm", "test"]
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, env=env, check=True, timeout=10)
    for rel in paths:
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("old\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, env=env, check=True, timeout=10)
    subprocess.run(["git", *commit], cwd=tmp_path, env=env, check=True, timeout=10)
    base = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, env=env, text=True, timeout=10
    ).strip()
    for rel in paths:
        (tmp_path / rel).write_text("new\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, env=env, check=True, timeout=10)
    subprocess.run(["git", *commit], cwd=tmp_path, env=env, check=True, timeout=10)
    shutil.copy(WORKFLOW.parents[2] / ".dockerignore", tmp_path)
    out = subprocess.check_output(
        ["python3", "-I", str(WORKFLOW.parents[2] / "tools/ci_scope.py")],
        cwd=tmp_path,
        env={**env, "EVENT": event, "BASE": base},
        text=True,
        timeout=10,
    )
    flags = dict(line.split("=", 1) for line in out.splitlines())
    assert flags["browser"] == expected_browser
    assert flags["browser_checks"] == expected_checks


def test_viewer_coupled_checks_all_exist() -> None:
    """Every coupled viewer file and check name must match a real file in the checkout."""
    from tools.ci_scope import VIEWER_COUPLED_CHECKS

    root = WORKFLOW.parents[2]
    assert VIEWER_COUPLED_CHECKS
    for source, checks in VIEWER_COUPLED_CHECKS.items():
        assert (root / source).is_file(), f"missing coupled viewer source: {source}"
        assert 1 <= len(checks) <= 3, (
            f"{source} maps too many checks for single-screen smoke: {checks}"
        )
        for name in checks:
            check_file = root / f"tools/viewer/check_{name}.py"
            assert check_file.is_file(), f"missing coupled viewer check: {check_file}"


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        ((SCREEN,), {"browser"}),
        (("src/airsweeper/cli.py",), FULL - {"bench", "image"}),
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
    }
    docs = ("docs/guide.md",)
    assert classify(next_entry, docs, "merge_group", previous=SCREEN, modify=True) == set()
    assert classify(rebuilt, docs, "merge_group", modify=True) == set()


def test_batched_merge_group_scopes_all_commits_since_base(tmp_path: Path) -> None:
    """With HEADGREEN batching, merge_group diffs BASE..HEAD across every queued commit."""
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}
    commit = ["-c", "user.name=test", "-c", "user.email=test.invalid", "commit", "-qm", "test"]
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, env=env, check=True, timeout=10)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/guide.md").write_text("v0\n")
    (tmp_path / SCREEN).parent.mkdir(parents=True)
    (tmp_path / SCREEN).write_text("body{}\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, env=env, check=True, timeout=10)
    subprocess.run(["git", *commit], cwd=tmp_path, env=env, check=True, timeout=10)
    base = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, env=env, text=True, timeout=10
    ).strip()
    # Commit 1 changes a viewer screen; commit 2 changes only docs.
    (tmp_path / SCREEN).write_text("body{color:red}\n")
    subprocess.run(["git", "add", SCREEN], cwd=tmp_path, env=env, check=True, timeout=10)
    subprocess.run(["git", *commit], cwd=tmp_path, env=env, check=True, timeout=10)
    (tmp_path / "docs/guide.md").write_text("v1\n")
    subprocess.run(["git", "add", "docs/guide.md"], cwd=tmp_path, env=env, check=True, timeout=10)
    subprocess.run(["git", *commit], cwd=tmp_path, env=env, check=True, timeout=10)
    shutil.copy(WORKFLOW.parents[2] / ".dockerignore", tmp_path)
    assert _run_scope(tmp_path, "merge_group", base) == {"browser"}


def test_headgreen_merge_group_uses_main_sha_union_when_base_is_prior_queue_entry(
    tmp_path: Path,
) -> None:
    """When HEADGREEN sets BASE to an earlier queue entry, MAIN_SHA ensures the full batch union runs."""
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}
    commit = ["-c", "user.name=test", "-c", "user.email=test.invalid", "commit", "-qm", "test"]
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, env=env, check=True, timeout=10)
    for rel, content in ((SCREEN, "body{}\n"), ("docs/guide.md", "v0\n")):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    subprocess.run(["git", "add", "."], cwd=tmp_path, env=env, check=True, timeout=10)
    subprocess.run(["git", *commit], cwd=tmp_path, env=env, check=True, timeout=10)
    main_sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, env=env, text=True, timeout=10
    ).strip()
    # Entry 1 touches viewer static CSS; entry 2 touches only docs.
    (tmp_path / SCREEN).write_text("body{color:red}\n")
    subprocess.run(["git", "add", SCREEN], cwd=tmp_path, env=env, check=True, timeout=10)
    subprocess.run(["git", *commit], cwd=tmp_path, env=env, check=True, timeout=10)
    entry1_sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, env=env, text=True, timeout=10
    ).strip()
    (tmp_path / "docs/guide.md").write_text("v1\n")
    subprocess.run(["git", "add", "docs/guide.md"], cwd=tmp_path, env=env, check=True, timeout=10)
    subprocess.run(["git", *commit], cwd=tmp_path, env=env, check=True, timeout=10)
    shutil.copy(WORKFLOW.parents[2] / ".dockerignore", tmp_path)
    out = subprocess.check_output(
        ["python3", "-I", str(WORKFLOW.parents[2] / "tools/ci_scope.py")],
        cwd=tmp_path,
        env={
            **env,
            "EVENT": "merge_group",
            "BASE": entry1_sha,
            "MAIN_SHA": main_sha,
        },
        text=True,
        timeout=10,
    )
    flags = dict(line.split("=", 1) for line in out.splitlines())
    assert flags["browser"] == "full"


@pytest.mark.parametrize(
    ("paths", "expected_families"),
    [
        (("src/airsweeper/detectors/lora.py",), "lora,widechirp"),
        (("src/airsweeper/listen_dmr.py",), "dmr_short_lc,fourfsk"),
        (("src/airsweeper/listen_sensors.py",), "sensors"),
        (("src/airsweeper/data/quality/tones.toml",), "tones"),
        (
            (
                "src/airsweeper/listen_devices.py",
                "src/airsweeper/listen_home.py",
                "src/airsweeper/listen_fields.py",
                "tests/test_listen_home.py",
            ),
            "homematic,sensors,srd",
        ),
        (
            (
                "src/airsweeper/detectors/fourfsk.py",
                "src/airsweeper/listen_announcement.py",
                "src/airsweeper/listen_metadata.py",
                "src/airsweeper/synth/m17.py",
                "src/airsweeper/synth/narrow_voice.py",
            ),
            "analogue,dmr_short_lc,fourfsk,trunking",
        ),
        (
            (
                "src/airsweeper/packet_protocols.py",
                "src/airsweeper/synth/timebeacons.py",
            ),
            "fsk_checks,srd,timing",
        ),
        (("src/airsweeper/cli.py",), ""),
        (("src/airsweeper/detectors/lora.py", "src/airsweeper/cli.py"), ""),
    ],
)
def test_merge_group_bench_family_scoping(
    tmp_path: Path, paths: tuple[str, ...], expected_families: str
) -> None:
    """Single-detector merge groups scope bench to their families; core changes run all 6 shards."""
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}
    commit = ["-c", "user.name=test", "-c", "user.email=test.invalid", "commit", "-qm", "test"]
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, env=env, check=True, timeout=10)
    for rel in paths:
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("old\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, env=env, check=True, timeout=10)
    subprocess.run(["git", *commit], cwd=tmp_path, env=env, check=True, timeout=10)
    base = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, env=env, text=True, timeout=10
    ).strip()
    for rel in paths:
        (tmp_path / rel).write_text("new\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, env=env, check=True, timeout=10)
    subprocess.run(["git", *commit], cwd=tmp_path, env=env, check=True, timeout=10)
    shutil.copy(WORKFLOW.parents[2] / ".dockerignore", tmp_path)
    out = subprocess.check_output(
        ["python3", "-I", str(WORKFLOW.parents[2] / "tools/ci_scope.py")],
        cwd=tmp_path,
        env={**env, "EVENT": "merge_group", "BASE": base},
        text=True,
        timeout=10,
    )
    flags = dict(line.split("=", 1) for line in out.splitlines())
    assert flags["bench"] == "true"
    assert flags["bench_families"] == expected_families


def test_symlink_in_package(tmp_path: Path) -> None:
    paths = ("docs/guide.md", SCREEN)
    assert classify(tmp_path, paths, "merge_group", symlink=True) == FULL


RECIPES = """set shell := ["bash", "-c"]

# Run one share
[group('check')]
test-share share="1/1":
    run {{ quote(share) }}

    report
"""


@pytest.mark.parametrize(
    ("after", "expected"),
    [
        (RECIPES + "\n# Trim sources\ndecoder-trim lock='a': default\n    trim\n", {"ordinary"}),
        (RECIPES + "\n@tag name='a:b' *args:\n    tag\n", {"ordinary"}),
        (RECIPES + "\ntest-share share:\n    true\n", FULL),
        (RECIPES.replace("report", "true"), FULL),
        (RECIPES + "    another line\n", FULL),
        (RECIPES.replace("[group", "[no-exit-message]\n[group"), FULL),
        (RECIPES.replace('"-c"', '"-ec"'), FULL),
        (RECIPES + "\nset dotenv-load\n", FULL),
        (RECIPES + "\nexport CI := '1'\n", FULL),
        (RECIPES + "\nimport 'other.just'\n", FULL),
        (RECIPES + "\n# trailing comment\n", FULL),
    ],
)
def test_justfile_scope(tmp_path: Path, after: str, expected: set[str]) -> None:
    """Only a recipe that no suite could have run before leaves the suites alone."""
    assert rewrite(tmp_path, "justfile", RECIPES, after) == expected


def rewrite(tmp_path: Path, path: str, before: str, after: str) -> set[str]:
    """Classify one queue entry that replaces the whole text of a file."""
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}
    commit = ["-c", "user.name=test", "-c", "user.email=test.invalid", "commit", "-qm", "test"]
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, env=env, check=True, timeout=10)
    (tmp_path / path).parent.mkdir(exist_ok=True)
    for text in (before, after):
        (tmp_path / path).write_text(text)
        for args in (["add", path], commit):
            subprocess.run(["git", *args], cwd=tmp_path, env=env, check=True, timeout=10)
    base = subprocess.check_output(
        ["git", "rev-parse", "HEAD^1"], cwd=tmp_path, env=env, text=True, timeout=10
    ).strip()
    flags = subprocess.check_output(
        ["python3", "-I", str(WORKFLOW.parents[2] / "tools/ci_scope.py")],
        cwd=tmp_path,
        env={**env, "EVENT": "merge_group", "BASE": base},
        text=True,
        timeout=10,
    )
    result = dict(line.split("=", 1) for line in flags.splitlines())
    selected = {name for name, value in result.items() if value == "true"}
    if result["browser"] == "full":
        selected.add("browser")
    return selected


LISTS = """FULL = {"ordinary", "browser"}
DETECTORS = {f"{name}.py" for name in ["one", "two"]}
READERS = {"one"}
SHARED = {"one"}
STORES = {"one"}
BENCH = {
    "one",
    "two",
}
"""


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        ('"two",\n}', '"two",\n    "three",\n}', {"ordinary", "bench"}),
        ('SHARED = {"one"}', 'SHARED = {"one", "two"}', {"ordinary", "bench"}),
        ('STORES = {"one"}', 'STORES = {"one", "two"}', {"ordinary", "bench"}),
        ('    "two",\n', "", FULL),
        ('    "two",\n', '    "three",\n', FULL),
        ('READERS = {"one"}', 'READERS = {"one", "two"}', FULL),
        ('["one", "two"]', '["one", "two", "three"]', FULL),
        ('"ordinary", "browser"', '"ordinary"', FULL),
        ('"two",\n}', '"two",\n    name(),\n}', FULL),
        ('"two",\n}', '"two",\n', FULL),
    ],
)
def test_scope_list_changes(tmp_path: Path, before: str, after: str, expected: set[str]) -> None:
    """A name that can only add suites leaves them alone. Anything else takes the full gate."""
    changed = LISTS.replace(before, after)
    assert changed != LISTS
    assert rewrite(tmp_path, "tools/ci_scope.py", LISTS, changed) == expected


def test_shared_test_follows_its_importers(tmp_path: Path) -> None:
    """A test imported by a database test needs both suites, but no browser."""
    (tmp_path / "tests/viewer").mkdir(parents=True)
    (tmp_path / "tests/viewer/test_user.py").write_text("from tests.test_helper import x\n")
    paths = ("tests/test_helper.py",)
    assert classify(tmp_path, paths, "merge_group", modify=True) == {"ordinary", "database"}


def test_importers_follow_pytest_plugins_and_skip_stem_collisions(tmp_path: Path) -> None:
    """AST import tracing follows pytest_plugins and avoids unrelated same-stem matches."""
    (tmp_path / "tests/viewer").mkdir(parents=True)
    (tmp_path / "tools/viewer").mkdir(parents=True)
    (tmp_path / "tests/viewer/test_plugin_user.py").write_text(
        'pytest_plugins = ["tests.test_plugin_fixture"]\n'
    )
    (tmp_path / "tools/viewer/check_calls.py").write_text(
        "from tests.viewer.test_signal import helper\n"
    )
    # Same stem in another package must not trigger a false-positive match.
    (tmp_path / "tools/check_other.py").write_text("from other.test_plugin_fixture import x\n")
    assert classify(tmp_path, ("tests/test_plugin_fixture.py",), "merge_group", modify=True) == {
        "ordinary",
        "database",
    }
    assert classify(tmp_path, ("tests/viewer/test_signal.py",), "merge_group", modify=True) == {
        "database",
        "smoke",
    }
    assert classify(tmp_path, ("tests/viewer/test_signal.py",), "pull_request", modify=True) == {
        "database",
        "smoke",
    }


def _version_bump_repo(tmp_path: Path, overrides: dict[str, str] | None = None) -> str:
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}
    commit = ["-c", "user.name=test", "-c", "user.email=test.invalid", "commit", "-qm", "test"]
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, env=env, check=True, timeout=10)
    before = {
        ".release-please-manifest.json": '{".":"0.8.0"}\n',
        "CHANGELOG.md": "# Changelog\n",
        "pyproject.toml": '[project]\nname = "airsweeper"\nversion = "0.8.0"\n',
        "src/airsweeper/__init__.py": 'try:\n    __version__ = "0.8.0"\nexcept Exception:\n    __version__ = "0.8.0"\n',
        "uv.lock": '[[package]]\nname = "airsweeper"\nversion = "0.8.0"\n',
    }
    before["src/airsweeper/__init__.py"] = (
        'try:\n    __version__ = version("airsweeper")\n'
        'except PackageNotFoundError:\n    __version__ = "0.8.0"\n'
    )
    after = {
        ".release-please-manifest.json": '{".":"0.9.0"}\n',
        "CHANGELOG.md": "# Changelog\n\n## 0.9.0\n",
        "pyproject.toml": '[project]\nname = "airsweeper"\nversion = "0.9.0"\n',
        "src/airsweeper/__init__.py": (
            'try:\n    __version__ = version("airsweeper")\n'
            'except PackageNotFoundError:\n    __version__ = "0.9.0"\n'
        ),
        "uv.lock": '[[package]]\nname = "airsweeper"\nversion = "0.9.0"\n',
    }
    if overrides:
        after.update(overrides)
    for files in (before, after):
        for rel, content in files.items():
            target = tmp_path / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        subprocess.run(["git", "add", "."], cwd=tmp_path, env=env, check=True, timeout=10)
        subprocess.run(["git", *commit], cwd=tmp_path, env=env, check=True, timeout=10)
    shutil.copy(WORKFLOW.parents[2] / ".dockerignore", tmp_path)
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD^1"], cwd=tmp_path, env=env, text=True, timeout=10
    ).strip()


def _run_scope(tmp_path: Path, event: str, base: str, *, full_browser: bool = False) -> set[str]:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "GIT_CONFIG_NOSYSTEM": "1",
        "EVENT": event,
        "BASE": base,
        "BEFORE": "HEAD^1",
        "PROOF": "skipped:",
        "IMAGE_PROOF": "",
        "FULL_BROWSER": str(full_browser).lower(),
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_SHA": "a" * 40,
    }
    flags = subprocess.check_output(
        ["python3", "-I", str(WORKFLOW.parents[2] / "tools/ci_scope.py")],
        cwd=tmp_path,
        env=env,
        text=True,
        timeout=10,
    )
    result = dict(line.split("=", 1) for line in flags.splitlines())
    selected = {name for name, value in result.items() if value == "true"}
    if result["browser"] != "none":
        selected.add("browser" if result["browser"] == "full" else "smoke")
    return selected


def test_release_please_version_bump_only_skips_heavy_pr_jobs(tmp_path: Path) -> None:
    """Version-only Release Please bumps skip heavy PR jobs, but still run full queue and push gates."""
    base = _version_bump_repo(tmp_path)
    assert _run_scope(tmp_path, "pull_request", base) == set()
    assert _run_scope(tmp_path, "pull_request", base, full_browser=True) == FULL - {"bench"}
    assert _run_scope(tmp_path, "merge_group", base) == FULL
    assert _run_scope(tmp_path, "push", base) == FULL | {"version", "release"}


@pytest.mark.parametrize(
    "overrides",
    [
        {
            "pyproject.toml": '[project]\nname = "airsweeper"\nversion = "0.9.0"\nrequires-python = ">=3.15"\n'
        },
        {"uv.lock": '[[package]]\nname = "other"\nversion = "0.9.0"\n'},
        {"src/airsweeper/__init__.py": "x = 1\n"},
        {"src/airsweeper/extra.py": "x = 1\n"},
    ],
)
def test_non_version_change_beside_manifest_takes_full_pr_gate(
    tmp_path: Path, overrides: dict[str, str]
) -> None:
    """Any edit beyond the version strings falls back to normal full selection."""
    base = _version_bump_repo(tmp_path, overrides)
    assert _run_scope(tmp_path, "pull_request", base) == FULL - {"bench"} - {"browser"} | {"smoke"}
