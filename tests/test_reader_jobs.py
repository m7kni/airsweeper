"""Exercise reader jobs with local stand-ins, not installed decoders or models."""

import asyncio
import fcntl
import json
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pytest

from airsweeper import cli, listen_amateur, listen_space
from airsweeper.listen import decoder, openvino_job
from airsweeper.listen_readers import ReaderError
from airsweeper.synth import sondes
from airsweeper.synth.scene import write_scene
from tests.test_listen import _tool


@pytest.fixture
def record(tmp_path, monkeypatch):
    monkeypatch.setenv("EXAMPLE_PARENT", "parent only")
    monkeypatch.setenv("PATH", str(tmp_path))
    return f"""import json, os, resource, sys
from pathlib import Path
limits = [resource.getrlimit(k) for k in (resource.RLIMIT_CORE, resource.RLIMIT_AS, resource.RLIMIT_CPU)]
Path({str(tmp_path / "result")!r}).write_text(json.dumps([
    'EXAMPLE_PARENT' in os.environ, os.getcwd(), os.getenv('HOME'), os.getsid(0) == os.getpid(),
    limits, '-I' in sys.argv, os.stat('.').st_mode & 0o077]))
"""


def _check(tmp_path, *, python=False):
    inherited, work, home, leader, limits, isolated, shared = json.loads(
        (tmp_path / "result").read_text()
    )
    assert not inherited, "unexpected parent setting"
    assert work == home and not shared, "expected private working directory"
    assert leader, "expected a reader session"
    core, memory, cpu = limits
    assert core == [0, 0]
    assert 0 < memory[0] <= memory[1] and 0 < cpu[0] <= cpu[1]
    if python:
        assert isolated
    assert not Path(work).exists()


def test_reader_job_sonde_cli(tmp_path, record):
    _tool(tmp_path, "rs41mod", record + "assert sys.stdin.buffer.read().startswith(b'RIFF')\n")
    iq = sondes.rs41(np.random.default_rng(5), 3)
    write_scene(tmp_path / "recordings", "test", iq, 403000000, 48000)
    out = tmp_path / "private"
    assert (
        cli.main(
            [
                "listen",
                "403",
                "--data",
                str(tmp_path),
                "--out",
                str(out),
                "--database",
                str(out / "listen.db"),
                "--mode",
                "rs41",
                "--save-data",
            ]
        )
        == 0
    )
    _check(tmp_path)


def test_reader_job_amateur(tmp_path, record):
    _tool(tmp_path, "python3", record + "print(json.dumps(sys.stdin.read()))")
    assert listen_amateur._js8("test") == "test"
    _check(tmp_path, python=True)
    _tool(tmp_path, "python3", "raise SystemExit(7)")
    with pytest.raises(ReaderError, match="JS8 frame parser failed"):
        listen_amateur._js8("test")


def test_reader_job_space(tmp_path, record, monkeypatch):
    _tool(tmp_path, "profile", record + "print('[]')")
    monkeypatch.setenv("SATELLITES_PYTHON", str(tmp_path / "profile"))
    _tool(
        tmp_path,
        "gr_satellites",
        """import os
from pathlib import Path
assert 'EXAMPLE_PARENT' not in os.environ
assert os.environ['GR_SATELLITES_SUBMIT_TLM'] == 'no'
Path('result.kiss').touch()
""",
    )
    assert not list(listen_space.read(np.zeros(100, "c8"), 64000, "sat-telemetry", norad=1))
    _check(tmp_path, python=True)


def test_reader_job_parser(tmp_path, record, monkeypatch):
    monkeypatch.setenv("PATH", f"{tmp_path}:{Path(sys.executable).parent}")
    _tool(
        tmp_path,
        "iridium-extractor",
        "import os\nassert 'EXAMPLE_PARENT' not in os.environ\nprint('test')",
    )
    (tmp_path / "local_table.py").write_text("value = 'test'")
    _tool(
        tmp_path,
        "parser.py",
        record
        + """
import local_table
assert sys.stdin.read().strip() == local_table.value
assert sys.flags.isolated
""",
    )
    monkeypatch.setenv("IRIDIUM_PARSER", str(tmp_path / "parser.py"))
    assert not list(listen_space.read(np.zeros(100, "c8"), 1000000, "iridium"))
    _check(tmp_path)


@pytest.mark.parametrize("model", ["cohere-transcribe-2-nano", "atc-whisper"])
def test_reader_job_model(tmp_path, record, monkeypatch, model):
    monkeypatch.chdir(tmp_path)
    _tool(
        tmp_path,
        "model",
        record
        + """
assert os.environ['HF_HUB_OFFLINE'] == '1'
assert '-u' in sys.argv
if 'cohere-transcribe-2-nano' in sys.argv:
    assert sys.argv.pop() == '--word-timestamps'
else:
    assert '--word-timestamps' not in sys.argv
assert (Path(sys.argv[-1]) / 'model').is_file()
print(json.dumps({'ready': True}), flush=True)
sys.stdin.read()
""",
    )
    args = openvino_job._options(
        [
            "--python",
            "model",
            "--models",
            ".",
            "--root",
            "/source=/copy",
            "--dsn-file",
            "unused",
            "--word-timestamps",
        ]
    )

    async def ready():
        async with openvino_job._worker(args, model) as child:
            assert child.returncode is None

    asyncio.run(ready())
    _check(tmp_path, python=True)


@pytest.mark.parametrize("model", [True, False])
def test_reader_job_timeout(tmp_path, model):
    # Only the grandchild holds the lock. A stop file releases it even on test failure.
    lock = tmp_path / "busy"
    helper = tmp_path / "helper"
    helper.write_text("""import fcntl, time
from pathlib import Path
with Path(__file__).with_name('busy').open('w') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    print('{"ready":true}', flush=True)
    for _ in range(200):
        if Path(__file__).with_name('stop').exists():
            break
        time.sleep(0.05)
""")
    _tool(
        tmp_path,
        "model",
        f"import subprocess\nsubprocess.run([{sys.executable!r}, {str(helper)!r}], check=True, timeout=15)",
    )
    args = openvino_job._options(
        [
            "--python",
            str(tmp_path / "model"),
            "--models",
            str(tmp_path),
            "--root",
            "/source=/copy",
            "--dsn-file",
            "unused",
        ]
    )

    async def wait():
        async with openvino_job._worker(args, "test") as child:
            async with asyncio.timeout(0.1):
                await child.stdout.readline()

    try:
        if model:
            with pytest.raises(TimeoutError):
                asyncio.run(asyncio.wait_for(wait(), 3))
        else:
            with pytest.raises(subprocess.TimeoutExpired):
                decoder.capture([str(tmp_path / "model")], timeout=2, input=b"test")
        # SIGKILL is asynchronous, so the grandchild may hold the lock for a moment
        # after the group is killed. Left alone, it would keep it for ten seconds.
        deadline = time.monotonic() + 2
        with lock.open() as file:
            while True:
                try:
                    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > deadline:
                        raise
                    time.sleep(0.02)
    finally:
        (tmp_path / "stop").touch()
