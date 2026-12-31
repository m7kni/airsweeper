"""Container entry point. Only a licensed process loads the local SDRplay kit."""

import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import FrameType

KIT = Path(os.environ.get("AIRSWEEPER_DECODER_DIR") or "/decoders") / "sdrplay"
SOURCE = Path(__file__).parent / "play"
MODULE_ROOT = Path("/run/airsweeper-modules")
MODULE = "libsdrPlaySupport.so"


def build(kit: Path, modules: Path) -> None:
    # The API headers belong to the operator, not the public image. Build in
    # scratch space, never in the read-only mount. Only this module needs the
    # vendor library: do not change the CLI's loader search path.
    subprocess.run(
        [
            "g++",
            "-std=c++17",
            "-shared",
            "-fPIC",
            "-pthread",
            "-O2",
            "-DRF_GAIN_IN_MENU=1",
            f"-I{kit}/include",
            *sorted(SOURCE.glob("*.cpp")),
            "-Wl,-z,defs",
            f"-Wl,-rpath,{kit}/lib",
            f"-L{kit}/lib",
            "-lsdrplay_api",
            "-lSoapySDR",
            "-o",
            modules / MODULE,
        ],
        timeout=180,
        check=True,
        stderr=subprocess.DEVNULL,
    )


def ready(kit: Path) -> bool:
    # Bound a stalled vendor call and keep it out of the supervising process.
    return (
        subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import ctypes, sys\n"
                    "api = ctypes.CDLL(sys.argv[1])\n"
                    "if api.sdrplay_api_Open() != 0: sys.exit(1)\n"
                    "sys.exit(api.sdrplay_api_Close())"
                ),
                kit / "lib/libsdrplay_api.so",
            ],
            timeout=5,
            stderr=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            check=False,
        ).returncode
        == 0
    )


def stop(child: subprocess.Popen[bytes]) -> None:
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def supervise(kit: Path, modules: Path, args: list[str]) -> int:
    service = kit / "bin/sdrplay_apiService"
    if not kit.is_absolute() or any(c in str(kit) for c in ",:"):
        sys.exit("Use an absolute decoder folder without commas or colons")
    if not all(
        p.is_file() for p in (service, kit / "include/sdrplay_api.h", kit / "lib/libsdrplay_api.so")
    ):
        sys.exit(
            "Missing SDRplay service, headers or library in the decoder folder (default /decoders/sdrplay)"
        )
    build(kit, modules)
    # A successful link on noexec still leaves SoapySDR unable to map the
    # module. Check in a disposable process before starting the vendor API.
    try:
        subprocess.run(
            [
                sys.executable,
                "-c",
                "import ctypes, sys; ctypes.CDLL(sys.argv[1])",
                modules / MODULE,
            ],
            timeout=5,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except subprocess.SubprocessError:
        sys.exit(
            f"Cannot load SDRplay module: check the API library and mount a private tmpfs "
            f"with exec (not noexec) at {MODULE_ROOT}"
        )
    with subprocess.Popen(
        [service],
        env={**os.environ, "LD_LIBRARY_PATH": str(kit / "lib")},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as daemon:
        try:
            deadline = time.monotonic() + 10
            while daemon.poll() is None and time.monotonic() < deadline:
                if ready(kit) and daemon.poll() is None:
                    break
                time.sleep(0.1)
            else:
                sys.exit("SDRplay service did not start")
            env = {**os.environ, "SOAPY_SDR_PLUGIN_PATH": str(modules)}
            with subprocess.Popen(args, env=env) as app:
                try:
                    signal.signal(signal.SIGINT, lambda sig, _: app.send_signal(sig))
                    signal.signal(signal.SIGTERM, lambda sig, _: app.send_signal(sig))
                    while app.poll() is None:
                        if daemon.poll() is not None:
                            sys.exit("SDRplay service stopped")
                        time.sleep(0.1)
                    return app.returncode
                finally:
                    stop(app)
        finally:
            stop(daemon)


def interrupted(sig: int, _frame: FrameType | None) -> None:
    sys.exit(128 + sig)


def main(args: list[str], kit: Path = KIT) -> int:
    if os.environ.get("AIRSWEEPER_SDRPLAY_ACCEPT_LICENSE") != "1":
        os.execvp(args[0], args)
    signal.signal(signal.SIGINT, interrupted)
    signal.signal(signal.SIGTERM, interrupted)
    try:
        # Plain docker run can still use its ordinary temporary directory.
        root = MODULE_ROOT if MODULE_ROOT.is_dir() else None
        with tempfile.TemporaryDirectory(prefix="soapy-", dir=root) as modules:
            return supervise(kit, Path(modules), args)
    except OSError, subprocess.SubprocessError:
        sys.exit("Cannot start SDRplay: check the service, API kit and image architecture")


if __name__ == "__main__":
    sys.exit(main(["airsweeper", *sys.argv[1:]]))
