"""The published reference stays in step with the CLI and harvest reader menus."""

import re
import subprocess
import sys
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
