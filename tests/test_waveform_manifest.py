"""The optional CPU environment must declare exactly the pins setup installs."""

import os
import re
import shutil
import subprocess
import sys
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


def test_waveform_setup_uses_manifest_python(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    shutil.copyfile(root / "justfile", tmp_path / "justfile")
    (tmp_path / ".python-version").write_text("3.99\n")
    folder = tmp_path / "tools/waveform"
    folder.mkdir(parents=True)
    # Use the interpreter already running pytest and no wheels, so setup can run offline.
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    (folder / "pyproject.toml").write_text(
        f'[project]\nname = "waveform-test"\nversion = "0.0.0"\nrequires-python = "=={version}.*"\n'
    )
    (folder / "requirements.lock").touch()
    result = subprocess.run(
        ["just", "setup-waveform"],
        cwd=tmp_path,
        env={
            "HOME": str(tmp_path),
            "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
            "UV_OFFLINE": "1",
            "UV_PYTHON_DOWNLOADS": "never",
        },
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    actual = (
        subprocess.check_output(
            [
                str(folder / ".venv/bin/python"),
                "-I",
                "-c",
                "import sys; print('%d.%d' % sys.version_info[:2])",
            ],
            text=True,
            timeout=5,
        ).strip()
        if result.returncode == 0
        else result.stderr
    )
    assert actual == version, "setup-waveform did not select the manifest's Python"
