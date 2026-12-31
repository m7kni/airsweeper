"""Exercise the maintainer exporter with a small independent inventory."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INVENTORY = f"""
format = 1
layout = "/opt/decoders"

[programs.js8py]
result = "candidate"
path = "tools/js8env"
version = "1.2-test"
sha256_amd64 = "{"1" * 64}"
sha256_arm64 = "{"2" * 64}"
sha256_jsc_map_pickle = "{"3" * 64}"

[programs.excluded-example]
result = "left out"

[packages]
archive = "https://example.org/archive/ (sample)"

[packages.amd64]
example = {{ version = "2:1.2.3~rc1-1+b2", source = {{ name = "example-src", version = "2:1.2.3~rc1-1" }} }}

[packages.arm64]
example = {{ version = "1.2.3.456-2", source = {{ name = "other-src", version = "1.2.3.456-1" }} }}
"""


def export(tmp_path: Path, inventory: str) -> subprocess.CompletedProcess[str]:
    manifest = tmp_path / "manifest.toml"
    manifest.write_text(inventory, encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-m", "tools.decoder_manifest", str(manifest)],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


def test_export_preserves_format_one(tmp_path):
    result = export(tmp_path, INVENTORY)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "format": 1,
        "layout": "/opt/decoders",
        "programs": {
            "js8py": {
                "result": "candidate",
                "path": "tools/js8env",
                "version": "1.2-test",
                "sha256_amd64": "1" * 64,
                "sha256_arm64": "2" * 64,
                "sha256_jsc_map_pickle": "3" * 64,
            },
            "excluded-example": {"result": "left out", "path": None},
        },
        "packages": {
            "archive": "https://example.org/archive/ (sample)",
            "amd64": {
                "example": {
                    "version": "2:1.2.3~rc1-1+b2",
                    "source": "example-src",
                    "source_version": "2:1.2.3~rc1-1",
                }
            },
            "arm64": {
                "example": {
                    "version": "1.2.3.456-2",
                    "source": "other-src",
                    "source_version": "1.2.3.456-1",
                }
            },
        },
    }


@pytest.mark.parametrize(
    ("before", "after", "diagnostic"),
    [
        ('version = "1.2.3.456-1"', "version = 42", "source package version"),
        (f'sha256_jsc_map_pickle = "{"3" * 64}"', 'sha256_jsc_map_pickle = "bad"', "pickle"),
        ('result = "left out"', 'result = "left out"\npath = "bin/excluded"', "excluded-example"),
        ('path = "tools/js8env"', 'path = "tools/../js8env"', "js8py path"),
    ],
)
def test_export_rejects_invalid_inventory(tmp_path, before, after, diagnostic):
    assert before in INVENTORY
    result = export(tmp_path, INVENTORY.replace(before, after))
    assert result.returncode == 1
    assert result.stdout == ""
    assert diagnostic in result.stderr
