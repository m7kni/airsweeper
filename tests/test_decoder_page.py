"""The published reference stays in step with the CLI and harvest reader menus."""

import re
import subprocess
import sys
import tomllib
from collections import Counter
from pathlib import Path

from airsweeper.harvest.decode import EXTRA, registry

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "docs/decoders.md"


def test_decoder_page_matches_sources():
    subprocess.run(
        [sys.executable, "-m", "tools.decoder_page", "--check"],
        cwd=ROOT,
        timeout=30,
        check=True,
    )


def test_decoder_page_covers_listen_and_harvest_once():
    output = subprocess.check_output(
        [sys.executable, "-m", "airsweeper", "listen", "modes"],
        cwd=ROOT,
        text=True,
        timeout=30,
    )
    modes = Counter(
        word for line in output.splitlines() if line.startswith(" ") for word in line.split()
    )
    table = PAGE.read_text(encoding="utf-8").split("## Modes and readers\n")[1]
    table = table.split("### Viewer clip reader\n")[0]
    rows = [line.split("|") for line in table.splitlines() if line.startswith("| ")]
    assert (
        Counter(
            mode for row in rows for mode in re.findall(r"`([^`]+)`", row[2]) if mode != "listen"
        )
        == modes
    )
    assert Counter(
        reader for row in rows for reader in re.findall(r"`([^`]+)`", row[3])
    ) == Counter(EXTRA | registry().keys())


def test_detector_dependencies_stay_separate():
    page = PAGE.read_text(encoding="utf-8").split("## Modes and readers\n")[1]
    tables = page.split("### Other harvest readers\n")
    listen, harvest = (
        [line.split("|") for line in table.splitlines() if line.startswith("| ")]
        for table in tables
    )
    cases = {
        "ft8": ("jt9",),
        "ft4": ("jt9",),
        "js8": ("js8", "python3", "js8py"),
        "freedv-rade": ("rade_rx_iq",),
    }
    for name, tools in cases.items():
        [detector] = [row for row in harvest if f"`{name}`" in row[3]]
        assert detector[5].strip() == "None", (
            f"{name} detector should not require listen-mode tools"
        )
        assert detector[6].strip() == "Built in"
        [mode] = [row for row in listen if f"`{name}`" in row[2]]
        assert re.findall(r"`([^`]+)`", mode[5]) == list(tools)


def test_default_image_programs_match_bundle_inventory():
    with (ROOT / "deploy/decoder-sources/manifest.toml").open("rb") as source:
        entries = tomllib.load(source)["programs"]
    page = PAGE.read_text(encoding="utf-8")
    programs = page.split("## Outside programs\n")[1].split("## Receiver kits\n")[0]
    rows = {}
    for line in programs.splitlines():
        if line.startswith("| `"):
            _, name, _project, _licence, pin, included, _notes, _ = line.split("|")
            name = name.strip(" `")
            assert name not in rows
            rows[name] = (pin.strip(), included.strip())
    for name, entry in entries.items():
        if entry["result"] == "left out":
            assert rows[name][1] == "No / no", name
        else:
            assert rows[name] == (entry["version"], "Yes / yes"), name


def test_readerless_helpers_are_not_reader_dependencies():
    readers, programs = PAGE.read_text(encoding="utf-8").split("## Outside programs\n", 1)
    for name in ("ffmpeg-video", "tetrapol_dump"):
        assert f"`{name}`" not in readers
        [row] = [line for line in programs.splitlines() if line.startswith(f"| `{name}` |")]
        assert "No registered reader." in row, f"{name} should be marked as a readerless helper"
