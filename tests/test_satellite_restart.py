"""Satellite tools that hang, fail or reserve memory. Every program here is a stand-in."""

import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from airsweeper import listen_space
from airsweeper.listen import decoder
from airsweeper.listen_readers import ReaderError
from tests.test_listen import _tool

FRAME = b"invented"
# Invented STX sync packet with the checked channel list slot set to 100.
PACKET = bytes.fromhex("650000000064") + bytes(16) + bytes.fromhex("e552")
READINGS = {"sat-telemetry": ("gr_satellites", 64000), "orbcomm": ("satdump", 96000)}


@pytest.fixture
def tool(tmp_path, monkeypatch):
    """Install a tool that hangs a number of times. Only the hanging tries get a short limit."""
    tries = tmp_path / "tries"
    tries.touch()
    monkeypatch.setenv("PATH", str(tmp_path))
    _tool(tmp_path, "profile", "print('[]')")
    monkeypatch.setenv("SATELLITES_PYTHON", str(tmp_path / "profile"))

    def install(mode, hangs, then=""):
        name, rate = READINGS[mode]
        output = f"result.{'kiss' if mode == 'sat-telemetry' else 'frm'}"
        answer = (
            b"\xc0\x00" + FRAME + b"\xc0" if mode == "sat-telemetry" else PACKET.ljust(600, b"\0")
        )
        _tool(
            tmp_path,
            name,
            f"""import sys, time
from pathlib import Path
source = next(a for a in sys.argv if a.endswith('input.c64'))
assert Path(source).stat().st_size == 800
assert not {{p.name for p in Path('.').iterdir()}} - {{'input.c64'}}, 'left over output'
tries = Path({str(tries)!r})
tries.write_text(tries.read_text() + 'x')
if len(tries.read_text()) <= {hangs}:
    Path('partial.frm').write_bytes(b'partial')
    Path('folder').mkdir()
    Path({output!r}).write_bytes(b'partial')
    time.sleep(60)
{then}
Path({output!r}).write_bytes({answer!r})
""",
        )
        execute = decoder._execute

        def limited(command, *, timeout, **settings):
            hanging = command[0] == name and len(tries.read_text()) < hangs
            return execute(command, timeout=2 if hanging else timeout, **settings)

        monkeypatch.setattr(decoder, "_execute", limited)
        return lambda: list(listen_space.read(np.ones(100, "c8"), rate, mode, norad=1))

    return install, lambda: len(tries.read_text())


@pytest.mark.parametrize("mode", READINGS)
def test_hung_tool_is_started_again_without_its_partial_output(tool, mode):
    install, tries = tool
    (row,) = install(mode, hangs=4)()
    assert tries() == 5
    if mode == "sat-telemetry":
        assert row[2]["octets"] == len(FRAME)
    else:
        assert row[2]["channel_hz"] == 137250000


def test_tool_that_always_hangs_is_an_error(tool):
    install, tries = tool
    read = install("orbcomm", hangs=99)
    with pytest.raises(ReaderError) as caught:
        read()
    assert tries() == 6
    assert type(caught.value).__name__ == "ReaderTimeout"
    assert isinstance(caught.value.__cause__, subprocess.TimeoutExpired)


@pytest.mark.parametrize("mode", READINGS)
def test_tool_error_is_not_tried_again(tool, mode):
    install, tries = tool
    read = install(mode, hangs=0, then="sys.exit(7)")
    with pytest.raises(ReaderError, match="satellite decoder failed"):
        read()
    assert tries() == 1


@pytest.mark.parametrize(("runaway", "fits"), [(0, True), (5000, False)])
@pytest.mark.skipif(sys.platform != "linux", reason="Linux address space limit")
def test_many_processors_fit_and_a_runaway_tool_does_not(tool, runaway, fits):
    # As on 64 processors: a BLAS thread each and an allocation arena for each busy thread.
    reserve = f"""import mmap, os
arenas = min(96, int(os.getenv('MALLOC_ARENA_MAX', 512)))
threads = 33 + int(os.getenv('OPENBLAS_NUM_THREADS', 64))
try:
    kept = mmap.mmap(-1, (arenas * 64 + threads * 8 + {runaway}) << 20, prot=mmap.PROT_READ)
except OSError:
    sys.exit(1)
"""
    install, _ = tool
    read = install("sat-telemetry", hangs=0, then=reserve)
    if fits:
        assert len(read()) == 1
    else:
        with pytest.raises(ReaderError, match="satellite decoder failed"):
            read()


@pytest.mark.parametrize(("gib", "fits"), [(8, True), (17, False)])
@pytest.mark.skipif(sys.platform != "linux", reason="Linux address space limit")
def test_iridium_extractor_has_a_larger_limit(tmp_path, monkeypatch, gib, fits):
    monkeypatch.setenv("PATH", f"{tmp_path}:{Path(sys.executable).parent}")
    _tool(
        tmp_path,
        "iridium-extractor",
        f"import mmap\nkept = mmap.mmap(-1, {gib} << 30, prot=mmap.PROT_READ)\nprint('test')",
    )
    _tool(tmp_path, "parser.py", "import sys\nassert sys.stdin.read() == 'test\\n'")
    monkeypatch.setenv("IRIDIUM_PARSER", str(tmp_path / "parser.py"))
    reading = listen_space.read(np.zeros(100, "c8"), 1000000, "iridium")
    if fits:
        assert not list(reading)
    else:
        with pytest.raises(ReaderError, match="satellite decoder failed"):
            list(reading)
