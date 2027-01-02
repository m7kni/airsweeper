"""Select CI jobs from the tested Git tree. Unknown inputs take the full gate."""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
from contextlib import suppress
from functools import cache
from importlib.util import resolve_name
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
        "ble",
        "dect",
        "dgps",
        "dme",
        "dsc",
        "dvbt",
        "enocean",
        "ffsk_sync",
        "fx919",
        "modes",
        "nav_ident",
        "packet_fec",
        "pulse_train",
        "satellite",
        "timebeacons",
        "vdlreader",
        "waveforms",
    ]
}

# Files whose indirect consumers cannot be inferred from Python imports alone.
SHARED: set[str] = set()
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


def _module_name(path: str) -> str:
    return path.removesuffix(".py").replace("/", ".").removesuffix(".__init__")


@cache
def reverse_imports() -> dict[str, set[str]]:
    """Map every tests/ and tools/ Python file to the files that import it."""
    files = {
        _module_name(str(p)): str(p)
        for root in ("tests", "tools")
        for p in Path(root).rglob("*.py")
    }
    imported_by: dict[str, set[str]] = {}
    for mod, path in files.items():
        package = mod if path.endswith("/__init__.py") else mod.rpartition(".")[0]
        tree = None
        with suppress(OSError, SyntaxError):
            tree = ast.parse(Path(path).read_bytes())
        if tree is None:
            continue
        targets: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                targets.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                with suppress(ValueError):
                    base = resolve_name("." * node.level + (node.module or ""), package)
                    targets.add(base)
                    targets.update(f"{base}.{alias.name}" for alias in node.names)
            elif isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "pytest_plugins" for t in node.targets
            ):
                with suppress(ValueError, SyntaxError):
                    plugins = ast.literal_eval(node.value)
                    if isinstance(plugins, str):
                        targets.add(plugins)
                    elif isinstance(plugins, (list, tuple)):
                        targets.update(item for item in plugins if isinstance(item, str))
        for target in targets:
            name = target
            while name:
                if name in files and files[name] != path:
                    imported_by.setdefault(files[name], set()).add(path)
                name = name.rpartition(".")[0]
    return imported_by


def importers(path: str) -> set[str]:
    """Every test and tool that imports this one, directly or through another."""
    if not path.startswith(("tests/", "tools/")) or not path.endswith(".py"):
        return set()
    graph = reverse_imports()
    found, pending = set(), [path]
    while pending:
        new = graph.get(pending.pop(), set()) - found - {path}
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
    if path in {
        "tests/viewer/rolling.py",
        "tests/viewer/rolling_service.py",
        "tests/viewer/archive_duckdb.py",
    }:
        return {"database"}
    # Deployment files, licence records and release tools are read by their own
    # tests, never by the viewer or the benchmark.
    if re.fullmatch(
        r"deploy/.+|tools/(?:decoder_\w+|check_cluster|check_decoders|reference_iq)\.py", path
    ) or (path.startswith(("tools/radio/", "tools/decoder-fixture/"))):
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
    if path in {
        "tools/check_recording_calls.py",
        "tools/check_spectrum_bands.py",
        "tools/check_survey_export.py",
        "tools/check_table_filters.py",
        "tools/check_waterfall.py",
        "tools/viewer/demo_smoke.py",
        "tools/viewer/dev.py",
        "tools/viewer/dev_smoke.py",
        "tools/viewer/register_parity.py",
    }:
        return set()
    if path == "tools/viewer/smoke.py":
        return {"browser"}
    if path in {"tools/viewer/run.py", "tools/viewer/share.py", "tools/viewer/audit.py"}:
        return {"database", "browser"}
    if path in {"tools/viewer/scale.py", "tools/viewer/scale_screens.py"}:
        return {"database"}
    if re.fullmatch(r"tools/viewer/check_\w+\.py", path):
        return {"browser"}
    if path == "tests/viewer/test_pointer.py":
        return {"database", "browser"}
    if path == "tests/viewer/test_identity_schemes.py":
        return {"ordinary"}
    if path in {
        "tests/viewer/__init__.py",
        "tests/viewer/data/__init__.py",
        "tests/viewer/data/servers.py",
    }:
        return FULL - {"bench"}
    if re.fullmatch(r"tests/viewer/(?:conftest|contract|secret|data/\w+)\.py", path):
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
    if relative == "viewer/static/core/names.js":
        return {"ordinary", "database", "browser", "image"}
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


VERSION_RE = re.compile(r"\d+\.\d+\.\d+(?:[-+][\w.-]+)?")
VERSION_FILES = {
    "CHANGELOG.md",
    ".release-please-manifest.json",
    "pyproject.toml",
    "uv.lock",
    "src/airsweeper/__init__.py",
}


def only_version_bump(base: str, changed: list[tuple[str, bytes]]) -> bool:
    """Whether a pull request only updates Release Please version markers and CHANGELOG.md."""
    paths = dict(changed)
    if (
        not paths
        or ".release-please-manifest.json" not in paths
        or not paths.keys() <= VERSION_FILES
    ):
        return False
    for path, kind in paths.items():
        if kind != b"M" and not (path == "CHANGELOG.md" and kind == b"A"):
            return False

    def blob(ref: str, path: str) -> str:
        return git("show", f"{ref}:{path}").decode()

    with suppress(OSError, subprocess.SubprocessError, UnicodeDecodeError, ValueError):
        old_manifest = json.loads(blob(base, ".release-please-manifest.json"))
        new_manifest = json.loads(blob("HEAD", ".release-please-manifest.json"))
        if (
            not isinstance(old_manifest, dict)
            or not isinstance(new_manifest, dict)
            or old_manifest.keys() != new_manifest.keys()
            or not all(
                isinstance(v, str) and VERSION_RE.fullmatch(v)
                for v in (*old_manifest.values(), *new_manifest.values())
            )
        ):
            return False

        def single_line_version_diff(path: str, pattern: str, prev_line: str | None = None) -> bool:
            if path not in paths:
                return True
            old_lines = blob(base, path).splitlines()
            new_lines = blob("HEAD", path).splitlines()
            if len(old_lines) != len(new_lines):
                return False
            diffs = [
                (i, a, b)
                for i, (a, b) in enumerate(zip(old_lines, new_lines, strict=True))
                if a != b
            ]
            if len(diffs) != 1:
                return False
            idx, before, after = diffs[0]
            if prev_line is not None and (idx == 0 or old_lines[idx - 1] != prev_line):
                return False
            return bool(re.fullmatch(pattern, before) and re.fullmatch(pattern, after))

        ver = VERSION_RE.pattern
        return (
            single_line_version_diff("pyproject.toml", rf'version = "{ver}"')
            and single_line_version_diff(
                "src/airsweeper/__init__.py", rf'    __version__ = "{ver}"'
            )
            and single_line_version_diff("uv.lock", rf'version = "{ver}"', 'name = "airsweeper"')
        )
    return False


# Detector/synth/quality family names accepted by `airsweeper bench --family`.
FAMILIES = {
    "alternation",
    "amateur",
    "analogue",
    "artefact",
    "aviation",
    "ble_adv",
    "broadcast",
    "burst_formats",
    "calling",
    "cc50",
    "cellular",
    "dect",
    "dmr_short_lc",
    "dsc",
    "fast_pair",
    "fourfsk",
    "fsk_checks",
    "gen2",
    "general",
    "hdlc",
    "hfdl",
    "homematic",
    "ieee802154",
    "interference",
    "interrogation",
    "lj1200",
    "lora",
    "mains",
    "modes",
    "navtex",
    "ofdm",
    "orbcomm",
    "packet",
    "paging",
    "polled_fsk",
    "qam_packet",
    "radar",
    "sample_clock",
    "satellite",
    "sensors",
    "slowlink",
    "sondes",
    "srd",
    "telemetry",
    "tetra",
    "timing",
    "tones",
    "trunked_framing",
    "trunking",
    "unrecognised",
    "weak_modes",
    "widechirp",
}
BENCH_PATH_FAMILIES: dict[str, set[str]] = {
    "src/airsweeper/detectors/lora.py": {"lora", "widechirp"},
    "src/airsweeper/listen_announcement.py": {"dmr_short_lc"},
    "src/airsweeper/listen_bursts.py": {"burst_formats"},
    "src/airsweeper/listen_devices.py": {"sensors", "srd", "homematic"},
    "src/airsweeper/listen_dmr.py": {"fourfsk", "dmr_short_lc"},
    "src/airsweeper/listen_dmr_data.py": {"fourfsk", "dmr_short_lc"},
    "src/airsweeper/listen_home.py": {"homematic", "sensors", "srd"},
    "src/airsweeper/listen_lj1200.py": {"lj1200"},
    "src/airsweeper/listen_metadata.py": {"dmr_short_lc", "fourfsk", "trunking"},
    "src/airsweeper/listen_mpt.py": {"trunking", "trunked_framing"},
    "src/airsweeper/listen_qam_packet.py": {"qam_packet"},
    "src/airsweeper/listen_readers.py": {"fsk_checks", "srd"},
    "src/airsweeper/listen_sensors.py": {"sensors"},
    "src/airsweeper/listen_sgb.py": {"satellite"},
    "src/airsweeper/listen_slowlink.py": {"slowlink"},
    "src/airsweeper/listen_srd.py": {"srd"},
    "src/airsweeper/listen_tones.py": {"tones"},
    "src/airsweeper/packet_protocols.py": {"fsk_checks", "srd"},
    "src/airsweeper/synth/acars.py": {"aviation"},
    "src/airsweeper/synth/dab_metadata.py": {"broadcast"},
    "src/airsweeper/synth/dmr_data.py": {"dmr_short_lc"},
    "src/airsweeper/synth/dsc_calls.py": {"dsc"},
    "src/airsweeper/synth/dstar.py": {"fourfsk"},
    "src/airsweeper/synth/fusion.py": {"fourfsk"},
    "src/airsweeper/synth/gsm_broadcast.py": {"cellular"},
    "src/airsweeper/synth/listen.py": {"analogue"},
    "src/airsweeper/synth/listen_modes.py": {"modes"},
    "src/airsweeper/synth/lte_broadcast.py": {"cellular"},
    "src/airsweeper/synth/m17.py": {"fourfsk"},
    "src/airsweeper/synth/narrow_voice.py": {"analogue"},
    "src/airsweeper/synth/nr_broadcast.py": {"cellular"},
    "src/airsweeper/synth/offline_decoders.py": {"fourfsk"},
    "src/airsweeper/synth/pulses.py": {"burst_formats"},
    "src/airsweeper/synth/reed_solomon.py": {"aviation", "packet"},
    "src/airsweeper/synth/timebeacons.py": {"timing"},
    "src/airsweeper/synth/traffic_light.py": {"trunking"},
    "src/airsweeper/synth/uat.py": {"aviation"},
    "src/airsweeper/synth/vdlreader.py": {"aviation"},
    "src/airsweeper/synth/waveforms.py": {"hdlc", "ofdm"},
    "src/airsweeper/synth/wefax.py": {"satellite"},
}


def bench_families_for(path: str) -> set[str] | None:
    """Return specific bench families for a leaf path, or None to require all 6 shards."""
    if path in BENCH_PATH_FAMILIES:
        return BENCH_PATH_FAMILIES[path]
    if m := re.fullmatch(r"src/airsweeper/(?:detectors|synth)/(\w+)\.py", path):
        return {m[1]} if m[1] in FAMILIES else None
    if m := re.fullmatch(r"src/airsweeper/data/quality/(\w+)\.toml", path):
        return {m[1]} if m[1] in FAMILIES else None
    return None


# Shared and screen viewer scripts coupled to specific browser checks on PRs.
# Keep each entry small (1-3 checks) so single-screen PRs stay on viewer-smoke
# (<= 6 checks), while broad shared-shell PRs promote naturally to full 4-shard
# viewer-browser.
VIEWER_COUPLED_CHECKS: dict[str, set[str]] = {
    "src/airsweeper/viewer/static/core/bursts.js": {"packet_diff"},
    "src/airsweeper/viewer/static/core/packet-diff.js": {"packet_diff"},
    "src/airsweeper/viewer/static/core/panel.js": {"detail_playback", "clearview_access"},
    "src/airsweeper/viewer/static/core/player.js": {"detail_playback", "player_shortcuts"},
    "src/airsweeper/viewer/static/core/results.js": {"results", "receptions", "packet_diff"},
    "src/airsweeper/viewer/static/core/suggestions.js": {"suggestions", "suggested_names"},
    "src/airsweeper/viewer/static/core/table_export.js": {"table_downloads", "packet_export"},
    "src/airsweeper/viewer/static/panel/identities.js": {
        "suggestions",
        "identity_controls",
        "release",
    },
    "src/airsweeper/viewer/static/panel/sequence.js": {"packet_diff"},
    "src/airsweeper/viewer/static/panel/summary.js": {
        "detail_playback",
        "clearview_access",
        "protection_tiers",
    },
    "src/airsweeper/viewer/static/screens/alerts.js": {"alerts", "alert_inbox"},
    "src/airsweeper/viewer/static/screens/calls.js": {
        "calls",
        "calls_layout",
        "clearview_access",
    },
    "src/airsweeper/viewer/static/screens/collections.js": {
        "collections",
        "collection_health",
    },
    "src/airsweeper/viewer/static/screens/devices.js": {
        "devices",
        "device_directory",
        "receptions",
    },
    "src/airsweeper/viewer/static/screens/messages.js": {"messages", "report_pictures"},
    "src/airsweeper/viewer/static/screens/packets.js": {
        "protocol_cards",
        "packet_diff",
        "packet_export",
    },
    "src/airsweeper/viewer/static/screens/pictures.js": {"pictures", "report_pictures"},
    "src/airsweeper/viewer/static/screens/recordings.js": {
        "recordings",
        "recording_controls",
    },
    "src/airsweeper/viewer/static/screens/rules.js": {"rules", "rule_toggle"},
    "src/airsweeper/viewer/static/screens/search.js": {"search_tabs", "receptions"},
    "src/airsweeper/viewer/static/screens/shared/call-groups.js": {
        "calls",
        "calls_layout",
    },
    "src/airsweeper/viewer/static/screens/sweep.js": {"sweep", "sweep_history"},
    "src/airsweeper/viewer/static/screens/tags/suggestions.js": {
        "suggestions",
        "suggested_names",
    },
    "src/airsweeper/viewer/static/screens/trunked.js": {"trunked", "table_downloads"},
}


def browser_tool(path: str) -> bool:
    """Whether a path is part of the browser test harness or CI selection."""
    return path in {
        "tools/viewer/run.py",
        "tools/viewer/share.py",
        "tools/viewer/smoke.py",
        "tools/viewer/audit.py",
        "tests/viewer/test_pointer.py",
        ".github/workflows/ci.yml",
        "tools/ci_scope.py",
        "justfile",
    }


def scope() -> tuple[set[str], set[str], set[str]]:
    """Use the event base for a queue entry and the PR merge's first parent for a PR.

    Returns (selected_jobs, bench_families, browser_checks).
    Empty bench_families means all 6 bench shards; browser_checks names changed
    tools/viewer/check_*.py modules and coupled viewer checks to run beside
    viewer-smoke on pull_request.
    """
    event = os.environ["EVENT"]
    if event == "schedule" and os.environ.get("PROOF") == "success:" + os.environ["GITHUB_SHA"]:
        return set(), set(), set()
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
        return selected, set(), set()
    if event == "pull_request":
        base = "HEAD^1"
    elif event == "merge_group":
        # Support both ALLGREEN (1 commit) and HEADGREEN (batched commits). Under
        # HEADGREEN, merge_group.base_sha is the previous queue entry rather than
        # the target branch tip. When MAIN_SHA is an ancestor of BASE, diff
        # MAIN_SHA..HEAD so the batch tip tests the union of every PR in the batch
        # and cannot bypass an earlier entry's required suites.
        base = os.environ.get("BASE", "")
        if not re.fullmatch(r"[0-9a-f]{40}", base):
            return FULL, set(), set()
        main_sha = os.environ.get("MAIN_SHA", "")
        if re.fullmatch(r"[0-9a-f]{40}", main_sha) and main_sha != base:
            main_anc = subprocess.run(
                ["git", "merge-base", "--is-ancestor", main_sha, base],
                capture_output=True,
                timeout=60,
                check=False,
            )
            if main_anc.returncode == 0:
                base = main_sha
        head_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], capture_output=True, text=True, timeout=60, check=False
        )
        ancestor = subprocess.run(
            ["git", "merge-base", "--is-ancestor", base, "HEAD"],
            capture_output=True,
            timeout=60,
            check=False,
        )
        if head_sha.returncode != 0 or head_sha.stdout.strip() == base or ancestor.returncode != 0:
            return FULL, set(), set()
    else:
        return FULL, set(), set()

    # Keep both ends of a rename. Type changes, symlinks and submodules can
    # change what other jobs read even when the path itself looks harmless.
    diff = git("diff", "--raw", "-z", "--no-renames", base, "HEAD", "--")
    if not diff:
        return FULL, set(), set()
    records = iter(diff.removesuffix(b"\0").split(b"\0"))
    changed: list[tuple[str, bytes]] = []
    for header, name in zip(records, records, strict=True):
        old, new, _, _, kind = header[1:].split()
        if {old, new} - {b"100644", b"100755", b"000000"}:
            return FULL, set(), set()
        changed.append((os.fsdecode(name), kind))
    full_browser = event == "pull_request" and os.environ.get("FULL_BROWSER") == "true"
    if event == "pull_request" and not full_browser and only_version_bump(base, changed):
        return set(), set(), set()
    selected = set()
    keep_browser = keep_queue_browser = keep_image = False
    bench_families: set[str] = set()
    browser_checks: set[str] = set()
    full_bench = False
    for path, kind in changed:
        if path == "justfile" and kind == b"M" and only_new_recipes(base):
            selected.add("ordinary")
            continue
        if path == "tools/ci_scope.py" and kind == b"M" and only_wider_lists(base):
            selected |= {"ordinary", "bench"}
            full_bench = True
            continue
        if not path.isprintable() or browser_tool(path):
            keep_browser = True
            keep_queue_browser = True
        if (
            event == "pull_request"
            and kind in {b"A", b"M"}
            and (m := re.fullmatch(r"tools/viewer/check_([A-Za-z0-9_]+)\.py", path))
        ):
            browser_checks.add(m[1])
        if event == "pull_request" and kind in {b"A", b"M"} and path in VIEWER_COUPLED_CHECKS:
            browser_checks.update(VIEWER_COUPLED_CHECKS[path])
        needs = jobs(path, kind.decode())
        if "browser" in needs and (
            path.startswith(("src/airsweeper/viewer/static/", "tools/viewer/"))
            or path
            in {
                "tests/viewer/test_pointer.py",
                "tests/viewer/conftest.py",
                "tests/viewer/contract.py",
                "tests/viewer/data/servers.py",
            }
            or not path.startswith(("src/airsweeper/", "tests/"))
        ):
            keep_queue_browser = True
        # Package and ordinary test code rarely breaks the container build.
        # Keep dual-arch image builds for Docker/dependency/deploy/decoder inputs,
        # and on merge_group also for container-only image tests.
        if "image" in needs and (
            not path.startswith(("src/airsweeper/", "tests/"))
            or (event == "merge_group" and path == "tests/image_paging.py")
        ):
            keep_image = True
        if "bench" in needs:
            fams = bench_families_for(path) if kind in {b"A", b"M"} else None
            if fams is None:
                full_bench = True
            else:
                bench_families.update(fams)
        selected.update(needs)
    if len(browser_checks) > 6:
        keep_browser = True
        browser_checks.clear()
    if full_browser:
        selected.add("browser")
    elif "browser" in selected and (
        (event == "pull_request" and not keep_browser)
        or (event == "merge_group" and not keep_queue_browser)
    ):
        selected.remove("browser")
        selected.add("smoke")
    if event in {"pull_request", "merge_group"} and not keep_image:
        selected.discard("image")
    if "browser" in selected:
        selected.discard("smoke")
    if "bench" not in selected or event != "merge_group" or full_bench or not bench_families:
        bench_families = set()
    if "smoke" not in selected or event != "pull_request" or "browser" in selected:
        browser_checks = set()
    return selected, bench_families, browser_checks


if __name__ == "__main__":
    chosen, bench_families, browser_checks = scope()
    # The merge queue benches the exact tree that lands, so a pull request does not bench it too.
    if os.environ["EVENT"] == "pull_request":
        chosen = chosen - {"bench"}
        bench_families = set()
    mode = "full" if "browser" in chosen else "smoke" if "smoke" in chosen else "none"
    print(f"browser={mode}")
    print(f"bench_families={','.join(sorted(bench_families))}")
    print(f"browser_checks={','.join(sorted(browser_checks))}")
    for job in sorted((FULL - {"browser"}) | {"release", "version"}):
        print(f"{job}={str(job in chosen).lower()}")
