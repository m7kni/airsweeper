"""The optional CPU environment must declare exactly the pins setup installs."""

import re
import tomllib
from pathlib import Path


def test_waveform_manifest_matches_hash_lock():
    folder = Path(__file__).resolve().parents[1] / "tools" / "waveform"
    with (folder / "pyproject.toml").open("rb") as source:
        manifest = tomllib.load(source)

    lock = (folder / "requirements.lock").read_text(encoding="utf-8")
    pins = []
    for line in lock.replace("\\\n", " ").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        pin, *hashes = line.split()
        assert re.fullmatch(r"[\w.-]+==[\w.+-]+", pin)
        assert hashes and all(re.fullmatch(r"--hash=sha256:[0-9a-f]{64}", h) for h in hashes)
        pins.append(pin)
    assert sorted(manifest["project"]["dependencies"]) == sorted(pins)
