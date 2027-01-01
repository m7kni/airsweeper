"""Select CI jobs from the tested Git tree. Unknown inputs take the full gate."""

from __future__ import annotations

import ast
import os
import re
import subprocess
from contextlib import suppress
from functools import cache
from pathlib import Path

FULL = {"ordinary", "database", "browser", "image", "bench"}

# Harvest's database tests and bench discover every detector. The browser loads
# synth and taxonomy too, but only imports specific detectors via listen, harvest
# and viewer.redecode, plus local packet commands via cli. List independent leaves only.
DETECTORS = {
    f"src/airsweeper/detectors/{name}.py"
    for name in [
        "alternation",
        "dmr_short_lc",
        "gen2",
        "interference",
        "qam_packet",
        "satellite",
        "sondes",
        "timing",
    ]
} | {"src/airsweeper/listen_sgb.py"}  # Imported by the satellite detector.
# listen_readers checks for these modules at startup. Only the selected packet
# modes import them. Changes in membership must still exercise discovery.
READERS = {
    f"src/airsweeper/listen_{name}.py"
    for name in [
        "dme",
        "enocean",
        "ffsk_sync",
        "nav_ident",
        "packet_fec",
        "pulse_train",
        "satellite",
        "vdlreader",
    ]
}

# Includes indirect fixture imports from tools.viewer and tests.viewer.data.
SHARED = {
    "tests/viewer/test_app.py",
    "tests/viewer/test_edits.py",
    "tests/viewer/test_jobs.py",
    "tests/viewer/test_media_catalogue.py",
    "tests/viewer/test_redecode.py",
    "tests/viewer/test_refresh.py",
    "tests/viewer/test_search.py",
    "tests/viewer/test_signal.py",
    "tests/viewer/test_unknown.py",
    "tests/viewer/test_waveforms.py",
    "tests/test_listen_trunked_readers.py",
    "tests/test_harvest_cluster.py",
    "tests/test_harvest_move_pg.py",
    "tests/test_web_recording_calls.py",
    "tests/test_listen_sgb.py",
    "tests/test_ci_paths.py",
    "tests/test_ci_queue.py",
    "tests/test_ci_dependencies.py",
}
IMAGE_TESTS = {
    "tests/detectors/test_sensors.py",
    "tests/test_listen_home.py",
    "tests/test_listen_sensors.py",
    "tests/test_listen_devices.py",
}


# The viewer reads these stores, projections and media directly. Every other
# module needs one real-page pass, not every interaction in both themes.
STORES = {
    "catalogue.py",
    "listen_store.py",
    "listen_search.py",
    "listen_conversations.py",
    "listen_transcripts.py",
    "listen_embed.py",
    "listen_enhance.py",
    "listen_metadata.py",
    "listen_pages.py",
    "listen_devices.py",
    "harvest/leases.py",
    "harvest/replica.py",
    "harvest/evidence.py",
    "harvest/move_schema.py",
    "harvest/copies.py",
    "harvest/store.py",
    "picture_rules.py",
    "web/queries.py",
}
# Top-level modules the bench command loads. test_ci_dependencies fails when one is missing.
BENCH = {
    "__init__",
    "__main__",
    "bench",
    "calling",
    "candidates",
    "catalogue",
    "channel",
    "cli",
    "config",
    "dab_fic",
    "decoder_extra",
    "decoder_install",
    "decoder_kit",
    "decoder_process",
    "decoder_programs",
    "diagnostics",
    "dmr_keyring",
    "dvbt",
    "dvbt2_p1",
    "examine",
    "folding",
    "framing",
    "fsk_checks",
    "gen2",
    "local_packets",
    "merge",
    "model",
    "naming",
    "packet_protocols",
    "packet_rules",
    "packet_spec",
    "packs",
    "reductions",
    "sigmf",
    "slicing",
    "storage",
    "stream_bank",
    "survey",
    "taxonomy",
    "telemetry",
    "trial",
    "varicode",
}


@cache
def import_lines() -> dict[str, str]:
    """The import lines of every test and tool in the tested tree."""
    return {
        str(p): "\n".join(re.findall(r"^\s*(?:from|import)\s.*", p.read_text(), re.MULTILINE))
        for root in ("tests", "tools")
        for p in Path(root).rglob("*.py")
    }


def importers(path: str) -> set[str]:
    """Every test and tool that imports this one, directly or through another."""
    if not re.fullmatch(r"(?:tests|tools)/(?:\w+/)*(?:test_\w+|\w+_test|check_\w+)\.py", path):
        return set()
    found, pending = set(), [path]
    while pending:
        name = re.compile(rf"\b{Path(pending.pop()).stem}\b")
        new = {p for p, lines in import_lines().items() if name.search(lines)} - found - {path}
        found |= new
        pending += new
    return found


def in_image(path: str) -> bool:
    """Whether the Docker build can read this path. Without the list, assume it can."""
    try:
        lines = Path(".dockerignore").read_text().splitlines()
    except OSError:
        return True
    allowed = [line[1:].rstrip("/") for line in lines if line.startswith("!")]
    return any(path == a or path.startswith(a + "/") for a in allowed)


def jobs(path: str, change: str) -> set[str]:
    """Keep the full browser suite for direct inputs and anything unrecognised."""
    selected = consumers(path, change)
    if "browser" not in selected or not path.startswith("src/airsweeper/"):
        return selected
    source = path.removeprefix("src/airsweeper/")
    if source in STORES:
        return selected
    if re.fullmatch(
        r"(?:(?:detectors|synth|listen|harvest|live|sources|web)/)?\w+\.py"
        r"|data/(?:types/|quality/|packets/|packs/\w+/)?[\w-]+\.toml",
        source,
    ):
        return (selected - {"browser"}) | {"smoke"}
    return selected


def consumers(path: str, change: str) -> set[str]:
    """Return all consumers, including test fixtures and files opened outside Python."""
    if not path.isprintable() or path in SHARED:
        return FULL
    selected = direct(path, change)
    for importer in importers(path):
        selected = selected | (FULL if importer in SHARED else direct(importer, "M"))
    return selected


def direct(path: str, change: str) -> set[str]:
    """Return the suites that open this file themselves."""
    if path in {
        "docs/decoders.md",
        "docs/telemetry.md",
        "deploy/airsweeper-jobs.json",
        "deploy/airsweeper-alerts.json",
    }:
        return {"ordinary"}
    if path in {
        "docs/viewer/export.md",
        "tests/viewer/core.test.mjs",
        "tests/test_listen_automatic.py",
        "tests/test_listen_search.py",
        "tests/test_call_input.py",
        "tests/test_call_rebuild.py",
        "tests/test_listen_conversation_batches.py",
        "tests/test_leases.py",
        "tests/test_discovery_finalise.py",
        "tests/test_harvest_helper_receipt.py",
        "tests/test_harvest_pass_idle.py",
        "tests/test_harvest_pass_queue.py",
        "tests/test_harvest_reporting.py",
        "tests/test_harvest_move_repair.py",
        "tests/test_harvest_evidence.py",
        "tests/test_export_acceptance.py",
        "tests/test_harvest_copies.py",
    }:
        return {"database"}
    if path in {"docs/viewer/deploy.md", "docs/viewer/compose.example.yml"}:
        return {"image"}
    if path == "docs.toml" or re.fullmatch(r"docs/(?:viewer/|designs/)?[^/]+\.md", path):
        return set()
    if path == "renovate.json":
        return set()
    if path == "THIRD_PARTY.md":
        # The image only copies this text. Removing it would break the build.
        return {"ordinary"} if change == "M" else {"ordinary", "image"}
    if re.fullmatch(r"(?:AGENTS|CONTRIBUTING|LOOP|SECURITY)\.md", path):
        return {"ordinary"}
    # pr-metadata lints workflows. Only ci.yml runs any of the suites below.
    if re.fullmatch(r"\.github/workflows/[\w-]+\.yml", path) and not path.endswith("/ci.yml"):
        return {"ordinary"}
    if path in {"Dockerfile", ".dockerignore"}:
        return {"ordinary", "image", "bench"}
    if path in {"tests/viewer/rolling.py", "tests/viewer/rolling_service.py"}:
        return {"database"}
    # Deployment files, licence records and release tools are read by their own
    # tests, never by the viewer or the benchmark.
    if re.fullmatch(r"deploy/.+|tools/(?:decoder_\w+|check_cluster|check_decoders)\.py", path) or (
        path.startswith(("tools/radio/", "tools/decoder-fixture/"))
    ):
        selected = {"ordinary"}
        if path.startswith("deploy/upstream/"):
            selected.add("database")
        if (
            in_image(path)
            or path == "tools/decoder_samples.py"
            or path.startswith(("deploy/cluster/", "deploy/upstream/", "tools/check_"))
        ):
            selected.add("image")
        return selected
    if path == "src/airsweeper/viewer/static/vendor/maplibre-LICENSE":
        return {"image", "browser", "database"}
    if path in {"src/airsweeper/cohere_batch.py", "src/airsweeper/listen/speech_windows.py"}:
        return FULL - {"bench"}
    if path in {"tests/native_stub.c", "tests/soapy_stub.c", "tools/dsd-pool.cpp"}:
        return {"ordinary"}
    if path == "tests/viewer/legacy_harvest.sql":
        return {"database"}
    if path == "src/airsweeper/bench.py":
        return {"ordinary", "image", "bench"}
    if path == "README.md":
        return {"ordinary", "image"}
    if re.fullmatch(r"tools/viewer/check_\w+\.py", path):
        return {"browser"}
    if path == "tests/viewer/test_pointer.py":
        return {"database", "browser"}
    if re.fullmatch(r"tests/viewer/test_\w+\.py", path):
        return {"database"}
    if path in IMAGE_TESTS:
        return {"ordinary", "image"}
    if re.fullmatch(r"tests/(?:detectors/|live/)?(?:test_\w+|\w+_test)\.py", path):
        return {"ordinary"}

    if path in DETECTORS:
        return FULL - {"browser"}
    # The offline replay integration runs against the database, not the browser.
    if change == "M" and path == "src/airsweeper/listen_meters.py":
        return {"ordinary", "image", "database"}
    if change == "M" and path in READERS:
        return {"ordinary", "image"}

    # The agent now uses live.dsp, so DSP edits also need browser smoke.
    # The mock live radios use live.app._wav. Only the database suite starts
    # the radio service. The speech backend is launched by the offline CLI.
    if path in {
        "src/airsweeper/live/radio.py",
        "src/airsweeper/listen/openvino_speech.py",
    }:
        return {"ordinary", "database", "image"}
    # Bench imports the command parser, detector adapters and their dependencies,
    # including the home reader via listen_devices. Removals take the full gate.
    if (
        change in {"A", "M"}
        and re.fullmatch(
            r"src/airsweeper/(?:(?:harvest|live|listen|web)/\w+\.py|listen_\w+\.(?:py|sql))", path
        )
        and path
        not in {
            "src/airsweeper/listen_devices.py",
            "src/airsweeper/listen_readers.py",
            "src/airsweeper/listen_dmr.py",
            "src/airsweeper/listen_dmr_data.py",
            "src/airsweeper/listen_announcement.py",
            "src/airsweeper/listen_metadata.py",
            "src/airsweeper/listen_lj1200.py",
            "src/airsweeper/listen_qam_packet.py",
            "src/airsweeper/listen_bursts.py",
            "src/airsweeper/listen_fields.py",
            "src/airsweeper/listen_home.py",
            "src/airsweeper/listen_mpt.py",
            "src/airsweeper/listen_sensors.py",
            "src/airsweeper/listen_slowlink.py",
            "src/airsweeper/listen_srd.py",
            "src/airsweeper/listen_tones.py",
        }
    ):
        return FULL - {"bench"}

    module = re.fullmatch(r"src/airsweeper/((?!listen_)\w+)\.py", path)
    if change in {"A", "M"} and module and module[1] not in BENCH:
        return FULL - {"bench"}

    if not path.startswith("src/airsweeper/viewer/"):
        return FULL
    relative = path.removeprefix("src/airsweeper/")
    # test_static runs Node over screen scripts, but does not read the screen CSS.
    if re.fullmatch(r"viewer/static/screens/[^/]+\.css", relative):
        return {"browser", "image"}
    if re.fullmatch(
        r"viewer/(?:(?:api/|edits/|media/|openapi/|query/|refresh/)?\w+\.py"
        r"|sql/(?:derived/|edit/|radio/)?[\w-]+\.sql"
        r"|static/(?:actions/|core/|panel/(?:shared/)?|screens/(?:map/|tags/)?|trunked/|vendor/)?"
        r"[\w.-]+\.(?:css|html|js|mjs))",
        relative,
    ):
        # Ordinary Node tests read web/static. Only test_static and Chromium
        # exercise the separate viewer bundle.
        if relative.startswith("viewer/static/"):
            return {"database", "browser", "image"}
        return FULL - {"bench"}
    return FULL


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], timeout=60)


def recipes(text: str) -> dict[str, str] | None:
    """Split a justfile into its recipes. Return None for anything else at the top level."""
    found: dict[str, str] = {}
    heading, name = "", None
    for line in text.splitlines():
        if not line.strip():
            continue
        if line[0].isspace():
            if name is None:
                return None
            found[name] += line + "\n"
        elif line.startswith(("#", "[", "set shell := ")):
            heading, name = heading + line + "\n", None
        elif (header := re.match(r"@?([\w-]+)(?:\s[^:]*)?:(?!=)", line)) and header[
            1
        ] not in found | dict.fromkeys(("alias", "export", "import", "mod", "set"), ""):
            name = header[1]
            found[name] = heading + line + "\n"
            heading = ""
        else:
            return None
    return None if heading else found


def only_new_recipes(base: str) -> bool:
    """Whether every recipe that a suite could already run is unchanged."""
    old, new = (recipes(git("show", f"{ref}:justfile").decode()) for ref in (base, "HEAD"))
    return bool(old and new) and old.items() <= new.items()


def only_wider_lists(base: str) -> bool:
    """Whether this file only gained names in lists that can add suites, never drop them."""

    def split(ref: str) -> tuple[str, dict[str, set[str]]]:
        tree = ast.parse(git("show", f"{ref}:tools/ci_scope.py"))
        lists = {}
        for node in tree.body:
            if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
                name = node.targets[0].id
                if name in {"BENCH", "SHARED", "STORES"}:
                    lists[name] = set(ast.literal_eval(node.value))
                    node.value = ast.Constant(None)
        return ast.dump(tree), lists

    # The CI step uses the runner's own Python, so keep to syntax it can read.
    with suppress(SyntaxError, ValueError, TypeError):
        (old_code, old), (new_code, new) = split(base), split("HEAD")
        return old_code == new_code and all(old[name] <= new[name] for name in old)
    return False


def browser_tool(path: str) -> bool:
    """Whether a path is part of the browser test harness or CI selection."""
    return path.startswith("tools/viewer/") or path in {
        "tests/viewer/test_pointer.py",
        ".github/workflows/ci.yml",
        "tools/ci_scope.py",
        "justfile",
    }


def scope() -> set[str]:
    """Use the event base for a queue entry and the PR merge's first parent for a PR."""
    event = os.environ["EVENT"]
    if event == "schedule" and os.environ.get("PROOF") == "success:" + os.environ["GITHUB_SHA"]:
        return set()
    if event == "push":
        files = git("diff", "--name-only", "-z", "--no-renames", os.environ["BEFORE"], "HEAD", "--")
        proved = (
            os.environ["GITHUB_REF"] == "refs/heads/main"
            and os.environ["PROOF"] == "success:" + os.environ["GITHUB_SHA"]
        )
        # Release Please owns this marker. Require fresh full CI on the exact
        # release push even when the final queue entry only needed smoke.
        version = b".release-please-manifest.json" in files.split(b"\0")
        selected = FULL.copy()
        if proved and not version:
            selected = {"image"}
            sha = os.environ["GITHUB_SHA"]
            if files and re.fullmatch("[0-9a-f]{40}", sha) and os.environ.get("IMAGE_PROOF") == sha:
                # A rewrite can put an already tested SHA back on main. Keep the
                # ordinary image gate unless this push advances the previous tip.
                with suppress(OSError, subprocess.SubprocessError):
                    git("merge-base", "--is-ancestor", os.environ["BEFORE"], "HEAD")
                    selected.clear()
        if version:
            selected.add("version")
        if any(
            p and not p.startswith(b".github/") and p != b"renovate.json"
            for p in files.split(b"\0")
        ):
            selected.add("release")
        return selected
    if event == "pull_request":
        base = "HEAD^1"
    elif event == "merge_group":
        # Each entry only tests its own change, so the queue must stay on ALLGREEN:
        # it requires ci-success on every earlier head. With squash the event base
        # is the preceding head (or main). GitHub rebuilds descendants after an
        # eviction. Never infer a base from a branch name or moving main.
        base = os.environ.get("BASE", "")
        if not base or git("log", "-1", "--format=%P").decode().strip() != base:
            return FULL
    else:
        return FULL

    # Keep both ends of a rename. Type changes, symlinks and submodules can
    # change what other jobs read even when the path itself looks harmless.
    diff = git("diff", "--raw", "-z", "--no-renames", base, "HEAD", "--")
    if not diff:
        return FULL
    records = iter(diff.removesuffix(b"\0").split(b"\0"))
    selected = set()
    full_browser = event == "pull_request" and os.environ.get("FULL_BROWSER") == "true"
    keep_browser = keep_image = False
    for header, name in zip(records, records, strict=True):
        old, new, _, _, kind = header[1:].split()
        if {old, new} - {b"100644", b"100755", b"000000"}:
            return FULL
        path = os.fsdecode(name)
        if path == "justfile" and kind == b"M" and only_new_recipes(base):
            selected.add("ordinary")
            continue
        if path == "tools/ci_scope.py" and kind == b"M" and only_wider_lists(base):
            selected |= {"ordinary", "bench"}
            continue
        if not path.isprintable() or browser_tool(path):
            keep_browser = True
        needs = jobs(path, kind.decode())
        # Package code goes into the image, but rarely breaks its build. The queue
        # builds it on both platforms before it lands.
        if "image" in needs and not path.startswith("src/airsweeper/"):
            keep_image = True
        selected.update(needs)
    if full_browser:
        selected.add("browser")
    elif event == "pull_request" and "browser" in selected and not keep_browser:
        selected.remove("browser")
        selected.add("smoke")
    if event == "pull_request" and not keep_image:
        selected.discard("image")
    if "browser" in selected:
        selected.discard("smoke")
    return selected


if __name__ == "__main__":
    chosen = scope()
    # The merge queue benches the exact tree that lands, so a pull request does not bench it too.
    if os.environ["EVENT"] == "pull_request":
        chosen = chosen - {"bench"}
    mode = "full" if "browser" in chosen else "smoke" if "smoke" in chosen else "none"
    print(f"browser={mode}")
    for job in sorted((FULL - {"browser"}) | {"release", "version"}):
        print(f"{job}={str(job in chosen).lower()}")
