"""Probe invented Python decoder paths in the release fixture, never a real kit."""

import os
import subprocess
import sys
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory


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
    js8py = import_module("js8py")
    assert js8py.__file__ and Path(js8py.__file__).resolve().is_relative_to(root / "tools/js8env")
    assert js8py.Js8 == "invented module"
    assert import_module("js8py.message").Js8Message == "invented message"


if __name__ == "__main__":
    check()
