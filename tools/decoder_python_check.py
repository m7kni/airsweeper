"""Probe invented Python decoder paths in the release fixture, never a real kit."""

import os
import shutil
import subprocess
import sys
import venv
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory


def test_isolated_python_links(tmp_path, monkeypatch):
    """Exercise the same invented payload without building unrelated image stages."""
    from airsweeper import decoder_programs, listen_space

    fixture = Path(__file__).with_name("decoder-fixture")
    root = tmp_path / "opt/decoders/root"
    site = root / "tools/js8env/lib/python3.14/site-packages"
    shutil.copytree(fixture / "python/js8py", site / "js8py")
    shutil.copyfile(fixture / "sample", site / "unrelated_fixture.py")
    script = root / "usr/src/iridium-toolkit/iridium-parser.py"
    script.parent.mkdir(parents=True)
    shutil.copyfile(fixture / "python/iridium-parser.py", script)
    dist = root / "usr/lib/python3/dist-packages"
    for name in (
        "crcmod",
        "pkg_resources",
        "jaraco",
        "more_itertools",
        "packaging",
        "setuptools/_vendor/platformdirs",
    ):
        package = dist / name
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("# invented dependency\n")
    (dist / "unrelated_fixture.py").write_text("# must not be importable\n")
    app = tmp_path / "opt/airsweeper"
    venv.EnvBuilder(with_pip=False).create(app)
    python = app / "bin/python3"
    installer = Path(__file__).with_name("decoder_python_links.py")
    subprocess.run([python, "-IS", installer, tmp_path], check=True, timeout=10)

    monkeypatch.delenv("IRIDIUM_PARSER", raising=False)
    default = decoder_programs.configured_target("iridium-parser.py")
    assert default == "/usr/src/iridium-toolkit/iridium-parser.py"
    monkeypatch.setenv("IRIDIUM_PARSER", str(tmp_path / default.lstrip("/")))
    parser = decoder_programs.find("iridium-parser.py", readable_script=True)
    result = subprocess.run(
        [python, "-I", __file__, root],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert parser and result.returncode == 0, f"isolated decoder paths unavailable: {result.stderr}"
    assert Path(parser).resolve() == script
    monkeypatch.setenv("PATH", f"{app / 'bin'}:{os.environ['PATH']}")
    with TemporaryDirectory() as work:
        assert listen_space._parse([parser], Path(work), b"").strip() == b"invented parser"


def test_image_python_consumers():
    """Run explicitly under pytest for the standalone image comparator."""
    image = subprocess.check_output(
        ["docker", "build", "-q", "--build-arg", "DECODER_IMAGE=invented-release", "."],
        text=True,
        timeout=480,
    ).strip()
    command = "docker run --rm -i --network none --pull never --read-only --tmpfs /tmp --entrypoint python3"
    result = subprocess.run(
        [*command.split(), image, "-I", "-"],
        input=Path(__file__).read_text(),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def check():
    from airsweeper import decoder_programs, listen_space

    assert os.getuid() == 10001
    assert not any(path.startswith("/opt/decoders") for path in sys.path)
    assert find_spec("unrelated_fixture") is None
    parser = decoder_programs.find("iridium-parser.py", readable_script=True)
    if not parser or not find_spec("js8py"):
        sys.exit("bundled Python decoders unavailable to isolated readers")
    root = Path("/opt/decoders/root")
    assert Path(parser).resolve() == root / "usr/src/iridium-toolkit/iridium-parser.py"
    with TemporaryDirectory() as work:
        assert listen_space._parse([parser], Path(work), b"").strip() == b"invented parser"
    check_js8py(root)


def check_js8py(root: Path):
    assert not any(Path(path).is_relative_to(root) for path in sys.path)
    assert find_spec("unrelated_fixture") is None
    dist = root / "usr/lib/python3/dist-packages"
    for name in (
        "crcmod",
        "pkg_resources",
        "jaraco",
        "more_itertools",
        "packaging",
        "platformdirs",
    ):
        spec = find_spec(name)
        assert spec and spec.origin, f"missing isolated decoder dependency: {name}"
        assert Path(spec.origin).resolve().is_relative_to(dist)
    js8py = import_module("js8py")
    assert js8py.__file__ and Path(js8py.__file__).resolve().is_relative_to(root / "tools/js8env")
    assert js8py.Js8 == "invented module"
    assert import_module("js8py.message").Js8Message == "invented message"


if __name__ == "__main__":
    if len(sys.argv) == 2:
        check_js8py(Path(sys.argv[1]))
    else:
        check()
