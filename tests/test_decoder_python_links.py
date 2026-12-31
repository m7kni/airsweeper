"""Exercise the image installer on invented Python packages."""

import subprocess
import venv
from pathlib import Path

import pytest


def _stage(image: Path) -> tuple[Path, list[Path | str]]:
    app = image / "opt/airsweeper"
    venv.EnvBuilder(with_pip=False).create(app)
    root = image / "opt/decoders/root"
    for file in (
        root / "usr/src/iridium-toolkit/iridium-parser.py",
        root / "tools/js8env/lib/python3.14/site-packages/js8py/__init__.py",
    ):
        file.parent.mkdir(parents=True)
        file.touch()
    installer = Path(__file__).parents[1] / "tools/decoder_python_links.py"
    return root / "usr/lib/python3/dist-packages", [app / "bin/python3", "-IS", installer, image]


def test_decoder_runtime_packages(tmp_path: Path):
    dist, command = _stage(tmp_path)
    vendor = dist / "setuptools/_vendor"
    for name in ("crcmod", "pkg_resources", "jaraco", "more_itertools", "packaging"):
        package = dist / name
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("value = 7\n")
    for package in (
        vendor / "platformdirs",
        vendor / "build_tool",
        dist / "setuptools",
        dist / "_distutils_hack",
    ):
        package.mkdir(parents=True, exist_ok=True)
        (package / "__init__.py").write_text("value = 3\n")
    (dist / "distutils-precedence.pth").touch()
    (dist / "setuptools-1.0.dist-info").mkdir()
    info = vendor / "platformdirs-1.0.dist-info"
    info.mkdir()
    (info / "LICENSE").write_text("invented notice")
    subprocess.run(command, check=True, timeout=10)
    assert not (dist / "setuptools").exists(), "expected runtime packages only"
    assert not (dist / "setuptools-1.0.dist-info").exists()
    assert not (dist / "_distutils_hack").exists()
    assert not (dist / "distutils-precedence.pth").exists()
    assert (dist / info.name / "LICENSE").read_text() == "invented notice"
    probe = """
import sys
sys.path.insert(0, sys.argv[1])
import pkg_resources, jaraco, packaging, platformdirs
assert pkg_resources.value == jaraco.value == packaging.value == 7
assert platformdirs.value == 3
"""
    subprocess.run([command[0], "-IS", "-c", probe, dist], check=True, timeout=10)


@pytest.mark.parametrize("link", ["usr/lib", "usr/lib/python3/dist-packages/setuptools/_vendor"])
def test_decoder_stage_rejects_linked_directories(tmp_path: Path, link: str):
    _, command = _stage(tmp_path)
    path = tmp_path / "opt/decoders/root" / link
    path.parent.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    path.symlink_to(outside, target_is_directory=True)
    result = subprocess.run(command, capture_output=True, text=True, timeout=10, check=False)
    assert result.returncode and "expected a real directory" in result.stderr
    assert path.is_symlink() and outside.is_dir()
