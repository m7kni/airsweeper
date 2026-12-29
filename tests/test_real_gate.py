"""Exercise the leak gate in disposable repositories, with invented signals only."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from airsweeper.synth.base import fm

SCAN = Path(__file__).resolve().parents[1] / "bin/leak-scan"


def run(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=root,
        env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | {"HOME": str(root)},
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )


def git(root: Path, *args: str) -> None:
    result = run(root, "git", *args)
    assert result.returncode == 0, result.stderr


def scan(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return run(root, sys.executable, str(SCAN), "--root", ".", "--public-only", *args)


def entry(name: str, data: bytes) -> dict[str, object]:
    return {
        "path": name,
        "sha256": hashlib.sha256(data).hexdigest(),
        "source": "invented generator",
        "author": "example project",
        "licence": "CC0-1.0",
        "privacy_reason": "An unmodulated tone contains no messages or identifiers.",
        "coordinator_approved": True,
    }


@pytest.fixture
def corpus(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Example")
    git(tmp_path, "config", "user.email", "example")
    (tmp_path / "leak-patterns.public.txt").write_text("marker\tre:^forbiddenmarker$\n")
    folder = tmp_path / "tests/real"
    folder.mkdir(parents=True)
    data = fm(np.zeros(8), 8000).tobytes()
    (folder / "tone.sigmf-data").write_bytes(data)
    (folder / "manifest.json").write_text(json.dumps([entry("tone.sigmf-data", data)]))
    git(tmp_path, "add", ".")
    return folder


def test_approved_sample(corpus: Path) -> None:
    root = corpus.parents[1]
    for mode in [("--path", "."), ("--staged",)]:
        result = scan(root, *mode)
        assert result.returncode == 0, result.stdout + result.stderr
    git(root, "commit", "-qm", "invented")
    result = scan(root, "--history")
    assert result.returncode == 0, result.stdout + result.stderr
    (root / "other.bin").write_bytes((corpus / "tone.sigmf-data").read_bytes())
    git(root, "add", ".")
    git(root, "commit", "-qm", "copy")
    assert "binary-not-allowed" in scan(root, "--history").stdout


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("source", ""),
        ("author", " "),
        ("licence", "private"),
        ("privacy_reason", None),
        ("coordinator_approved", 1),
        ("sha256", "0" * 64),
        ("path", "../tone.sigmf-data"),
        ("path", "/tone.sigmf-data"),
    ],
)
def test_invalid_record(corpus: Path, field: str, value: object) -> None:
    manifest = corpus / "manifest.json"
    rows = json.loads(manifest.read_bytes())
    rows[0][field] = value
    manifest.write_text(json.dumps(rows))
    root = corpus.parents[1]
    git(root, "add", ".")
    assert scan(root, "--staged").returncode == 2


def test_index_and_each_historical_snapshot(corpus: Path) -> None:
    root = corpus.parents[1]
    git(root, "commit", "-qm", "invented")
    sample = corpus / "tone.sigmf-data"
    sample.unlink()
    git(root, "add", ".")
    assert scan(root, "--staged").returncode == 2
    git(root, "commit", "-qm", "missing")
    (corpus / "manifest.json").unlink()
    git(root, "add", ".")
    git(root, "commit", "-qm", "removed")
    assert scan(root, "--history").returncode == 2


def test_unlisted_text_and_forbidden_metadata(corpus: Path) -> None:
    root = corpus.parents[1]
    meta = corpus / "tone.sigmf-meta"
    meta.write_text("forbiddenmarker")
    git(root, "add", ".")
    manifest = corpus / "manifest.json"
    rows = json.loads(manifest.read_bytes())
    rows.append(entry(meta.name, meta.read_bytes()))
    manifest.write_text(json.dumps(rows))
    assert scan(root, "--staged").returncode == 2
    git(root, "add", ".")
    assert "tone.sigmf-meta:1: marker" in scan(root, "--staged").stdout
    meta.write_bytes(b"\x00")
    rows[-1] = entry(meta.name, meta.read_bytes())
    manifest.write_text(json.dumps(rows))
    assert scan(root, "--path", ".").returncode == 2


def test_missing_manifest_and_links(corpus: Path) -> None:
    root = corpus.parents[1]
    manifest = corpus / "manifest.json"
    saved = manifest.read_bytes()
    manifest.unlink()
    assert scan(root, "--path", ".").returncode == 2
    sample = corpus / "tone.sigmf-data"
    sample.unlink()
    sample.symlink_to("other")
    manifest.write_bytes(saved)
    assert scan(root, "--path", ".").returncode == 2
    git(root, "add", ".")
    assert scan(root, "--staged").returncode == 2


def test_size_limits(corpus: Path) -> None:
    root = corpus.parents[1]
    data = (corpus / "tone.sigmf-data").read_bytes() * 15625
    manifest = corpus / "manifest.json"
    rows = []
    for i in range(20):
        name = f"tone{i or ''}.sigmf-data"
        (corpus / name).write_bytes(data)
        rows.append(entry(name, data))
    manifest.write_text(json.dumps(rows))
    assert scan(root, "--path", ".").returncode == 0
    extra = corpus / "extra.sigmf-data"
    extra.write_bytes(data[:8])
    manifest.write_text(json.dumps([*rows, entry(extra.name, data[:8])]))
    assert scan(root, "--path", ".").returncode == 2
    extra.unlink()
    (corpus / "tone.sigmf-data").write_bytes(data + data[:8])
    (corpus / "tone1.sigmf-data").unlink()
    manifest.write_text(json.dumps([entry("tone.sigmf-data", data + data[:8]), *rows[2:]]))
    assert scan(root, "--path", ".").returncode == 2
