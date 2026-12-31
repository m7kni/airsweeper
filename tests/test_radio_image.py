"""Offline container start with an invented service and API. No radio calls."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

START = Path(__file__).parents[1] / "tools/radio/start.py"


def launch(kit: Path, accept: str | None, command: str) -> subprocess.CompletedProcess[str]:
    env = {"PATH": os.environ["PATH"], "HOME": str(kit), "AIRSWEEPER_DECODER_DIR": str(kit.parent)}
    if accept is not None:
        env["AIRSWEEPER_SDRPLAY_ACCEPT_LICENSE"] = accept
    return subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, pathlib; sys.path.insert(0,sys.argv[1]); import start; "
                "start.SOURCE=pathlib.Path('source'); "
                "sys.exit(start.main([sys.executable, '-c', sys.argv[2]]))"
            ),
            str(START.parent),
            command,
        ],
        cwd=kit,
        env=env,
        timeout=20,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize("accept", [None, "true", "0"])
def test_without_acceptance_the_cli_runs_without_the_vendor_kit(tmp_path, accept):
    result = launch(tmp_path, accept, "import os; print(os.getenv('SOAPY_SDR_PLUGIN_PATH'))")
    assert result.returncode == 0 and result.stdout.strip() == "None"


def test_missing_kit_stops_before_the_command(tmp_path):
    result = launch(tmp_path, "1", "print('started')")
    assert result.returncode != 0 and not result.stdout
    assert "/decoders/sdrplay" in result.stderr


@pytest.fixture
def kit(tmp_path):
    if not sys.platform.startswith("linux"):
        pytest.skip("the image links Linux shared libraries")
    tmp_path = tmp_path / "sdrplay"
    tmp_path.mkdir()
    for folder in ("lib", "include", "bin", "source"):
        (tmp_path / folder).mkdir()
    (tmp_path / "include/sdrplay_api.h").write_text('extern "C" int sdrplay_api_Open();')
    (tmp_path / "source/receiver.cpp").write_text(
        '#include <sdrplay_api.h>\nextern "C" int check() { return sdrplay_api_Open(); }'
    )
    subprocess.run(
        ["cc", "-shared", "-fPIC", "-x", "c", "-", "-o", "lib/libsdrplay_api.so"],
        input=b'#include <unistd.h>\nint sdrplay_api_Open(void){return access("running",0);}'
        b"int sdrplay_api_Close(void){return 0;}",
        cwd=tmp_path,
        timeout=10,
        check=True,
    )
    (tmp_path / "lib/libSoapySDR.so").symlink_to("libsdrplay_api.so")
    service = tmp_path / "bin/sdrplay_apiService"
    service.write_text(
        f"#!{sys.executable}\nimport pathlib, time\n"
        "pathlib.Path('running').touch()\n"
        "while not pathlib.Path('stop').exists(): time.sleep(0.01)\n"
    )
    service.chmod(0o700)
    return tmp_path


def test_module_loads_only_with_the_running_service(kit):
    result = launch(
        kit,
        "1",
        "import ctypes, os; assert 'LD_LIBRARY_PATH' not in os.environ; "
        "module = os.environ['SOAPY_SDR_PLUGIN_PATH'] + '/libsdrPlaySupport.so'; "
        "assert ctypes.CDLL(module).check() == 0; print(module)",
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() and not Path(result.stdout.strip()).exists()


def test_unloadable_module_stops_before_service_or_command(kit, monkeypatch):
    # A successful compiler exit does not mean the worker can map the result.
    compiler = kit / "bin/g++"
    compiler.write_text(
        f"#!{sys.executable}\nimport pathlib, sys\n"
        "pathlib.Path(sys.argv[sys.argv.index('-o') + 1]).write_bytes(b'invalid module')\n"
    )
    compiler.chmod(0o700)
    monkeypatch.setenv("PATH", str(kit / "bin"), prepend=os.pathsep)
    result = launch(kit, "1", "print('started')")
    assert result.returncode != 0, "unloadable SDRplay module reached the command"
    assert not result.stdout and not (kit / "running").exists()
    assert "SDRplay" in result.stderr and "noexec" in result.stderr


def test_service_exit_before_readiness_stops_the_command(kit):
    (kit / "bin/sdrplay_apiService").write_text("#!/bin/sh\nexit 1\n")
    result = launch(kit, "1", "print('started')")
    assert result.returncode != 0 and not result.stdout
    assert "did not start" in result.stderr


def test_service_loss_ends_the_session(kit):
    result = launch(kit, "1", "import pathlib,time; pathlib.Path('stop').touch(); time.sleep(5)")
    assert result.returncode != 0 and "service stopped" in result.stderr
