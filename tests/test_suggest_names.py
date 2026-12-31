"""Invented comparisons through the offline name proposal command."""

import csv
import io
import json
import stat
import subprocess
import sys
from compression import zstd
from pathlib import Path

import pytest

from airsweeper import reference

CLEAR, TIED, CONFLICT, MISSING, WEAK = (50_001_000 + i * 25_000 for i in range(5))
FIRST = "EX Lantern Limited"
OTHER = "EX Wick Limited"
_ID = "EX-COMPARISON-ID"


def _register(folder: Path, version: str) -> None:
    text = io.StringIO()
    text.write(f"# Invented register, file dated {version}\n")
    writer = csv.writer(text)
    writer.writerow(reference.COLUMNS)
    for hz, name, lon in (
        (CLEAR, FIRST, 2),
        (CLEAR, OTHER, 1),
        (TIED, FIRST, 2),
        (TIED, OTHER, 1),
        (CONFLICT, FIRST, 2),
        (WEAK, FIRST, 2),
    ):
        writer.writerow((hz, 12500, "7K60FXE", "EX licence", "", "", "", 0, lon, name))
    (folder / reference.NAME).write_bytes(zstd.compress(text.getvalue().encode()))


def _evidence(folder: Path, uses: int, source: str) -> Path:
    parts = ["[position]\nlatitude = 0.0\nlongitude = 0.0\n"]
    for hz in (CLEAR, TIED, CONFLICT, MISSING, WEAK):
        parts.append(f'''
[[channels]]
protocol = "dmr"
hz = {hz}
uses = {uses}
frames = 24
signals = {{colour_codes = [5], identifiers = ["{_ID}"], utc_hours = [1, 2]}}
''')
    for hz, name, code in (
        (CLEAR, FIRST, 5),
        (TIED, FIRST, 5),
        (TIED, OTHER, 5),
        (CONFLICT, FIRST, 6),
        (WEAK, FIRST, 5),
    ):
        identifiers = f', identifiers = ["{_ID}"]' if hz != WEAK else ""
        parts.append(f'''
[[profiles]]
protocol = "dmr"
hz = {hz}
organisation = "{name}"
source = "{source}"
signals = {{colour_codes = [{code}]{identifiers}, utc_hours = [2, 3]}}
''')
    evidence = folder / "evidence.toml"
    evidence.write_text("\n".join(parts), encoding="utf-8")
    evidence.chmod(0o600)
    return evidence


def run_command(folder: Path, evidence: Path, output: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "airsweeper.suggest_names",
            str(evidence),
            str(output),
            "--register-dir",
            str(folder),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )


def proposals(folder: Path, *, updated: bool = False) -> Path:
    """Create the invented inputs and run the same module command used by an operator."""
    version = "2025-02-01" if updated else "2025-01-01"
    _register(folder, version)
    evidence = _evidence(folder, 12 if updated else 8, "Updated notes" if updated else "EX notes")
    output = folder / ("updated.json" if updated else "proposals.json")
    run = run_command(folder, evidence, output)
    assert run.returncode == 0, run.stderr
    assert not run.stdout
    return output


def test_ranks_only_corroborated_matches_and_keeps_inputs_private(tmp_path: Path) -> None:
    output = proposals(tmp_path)
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    text = output.read_text(encoding="utf-8")
    assert _ID not in text and "latitude" not in text and "longitude" not in text
    rows = {r["channel"]["hz"]: r for r in json.loads(text)["suggestions"]}
    clear, alternate = rows[CLEAR]["candidates"]
    assert clear["name"] == FIRST and not clear["context_only"]
    assert "Open Government Licence" in clear["source"] and "EX notes" in clear["source"]
    assert any("Identifiers" in reason for reason in clear["for"])
    assert any("overlap" in reason for reason in clear["for"])
    assert alternate["name"] is None and alternate["context_only"]
    tie = rows[TIED]["candidates"]
    assert [c["name"] for c in tie] == [None, None]
    assert all(c["context_only"] for c in tie)
    assert OTHER in " ".join(tie[0]["for"])  # nearer site orders context, never decides the tie
    assert FIRST in " ".join(tie[1]["for"])
    (conflict,) = rows[CONFLICT]["candidates"]
    assert conflict["name"] is None and conflict["context_only"]
    assert any("Colour codes" in reason for reason in conflict["against"])
    (weak,) = rows[WEAK]["candidates"]
    assert weak["name"] is None and weak["context_only"]
    assert any("Colour codes" in reason for reason in weak["for"])
    assert any("overlap" in reason for reason in weak["for"])
    assert rows[MISSING]["candidates"] == []


@pytest.mark.parametrize("owner_only", [False, True], ids=["public", "invalid"])
def test_refuses_unsuitable_evidence_without_echoing_it(tmp_path: Path, owner_only: bool) -> None:
    evidence = _evidence(tmp_path, 8, "EX notes")
    if owner_only:
        evidence.write_text(f"position = '{_ID}'", encoding="utf-8")
    else:
        evidence.chmod(0o644)
    output = tmp_path / "out.json"
    run = run_command(tmp_path, evidence, output)
    assert run.returncode != 0 and "Could not read evidence" in run.stderr
    assert _ID not in run.stderr and not output.exists()


def test_never_overwrites_an_existing_file(tmp_path: Path) -> None:
    output = proposals(tmp_path)
    before = output.read_bytes()
    run = run_command(tmp_path, _evidence(tmp_path, 100, "New notes"), output)
    assert run.returncode != 0 and "already exists" in run.stderr
    assert output.read_bytes() == before
