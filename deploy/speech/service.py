"""Check the Intel worker's mounts and run the installed replica job."""

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

from models import verify

PYTHON = "/opt/model/bin/python3.12"
MODELS = Path("/models")
DSN = Path("/run/speech.dsn")
ROOTS = (("SPEECH_PREFIX", Path("/audio")), ("SPEECH_OLDER_PREFIX", Path("/older")))
JOB = [sys.executable, "-m", "airsweeper.listen.openvino_job"]


def smoke():
    """Check both interpreters, installed imports and MP3 tool without mounts or GPU."""
    if not os.getuid() or sys.version_info[:3] != (3, 15, 3):
        raise SystemExit("Expected unprivileged Python 3.15.3")
    subprocess.run([*JOB, "--help"], check=True)
    from airsweeper.listen_transcribe import _pcm

    # Ten silent MPEG-1 layer III frames at 128 kbit/s, without padding.
    if not _pcm((bytes.fromhex("fffb9000") + bytes(413)) * 10, 16000).size:
        raise SystemExit("Missing MP3 decoder")
    subprocess.run(
        [
            PYTHON,
            "-I",
            "-c",
            (
                "import sys, openvino_genai, torch, transformers; "
                "assert sys.version_info[:3] == (3, 12, 16); print(sys.version)"
            ),
        ],
        check=True,
    )


def mounts(roots=ROOTS):
    """Check both host directories and the render node before opening the queue."""
    device = os.environ.get("SPEECH_RENDER", "")
    if (
        not re.fullmatch(r"/dev/dri/renderD[0-9]+", device)
        or not Path(device).is_char_device()
        or not os.access(device, os.R_OK | os.W_OK)
    ):
        raise SystemExit("Missing or inaccessible Intel render node. Check the device and group.")
    options = []
    for name, folder in roots:
        prefix = os.environ.get(name, "")
        if not Path(prefix).is_absolute() or "=" in prefix:
            raise SystemExit(f"Expected absolute stored audio prefix in {name}")
        if not folder.is_dir() or not os.access(folder, os.R_OK | os.X_OK):
            raise SystemExit(f"Unreadable audio folder: {folder}")
        options.extend(["--root", f"{prefix}={folder}"])
    return options


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--smoke", action="store_true")
    action.add_argument("--status", action="store_true")
    action.add_argument("--watch", action="store_true")
    action.add_argument("--check", type=int, metavar="N")
    args = parser.parse_args()
    if not os.getuid():
        parser.error("run as a non-root user")
    if args.smoke:
        smoke()
        return
    from airsweeper.listen_search import private

    try:
        if not private(DSN):
            raise ValueError
    except OSError, ValueError:
        raise SystemExit("Expected a private DSN file owned by the worker (mode 600)") from None
    command = [*JOB, "--dsn-file", str(DSN)]
    if not args.status:
        command.extend(mounts())
        try:
            subprocess.run(
                [
                    PYTHON,
                    "-I",
                    "-c",
                    (
                        "import openvino as ov; c = ov.Core(); "
                        "gpu, = [d for d in c.available_devices if d.startswith('GPU') "
                        "and c.get_property(d, 'DEVICE_TYPE') == ov.properties.device.Type.DISCRETE]"
                    ),
                ],
                check=True,
                timeout=60,
                stderr=subprocess.DEVNULL,
            )
        except subprocess.SubprocessError:
            raise SystemExit("OpenVINO needs one accessible discrete Intel GPU") from None
        try:
            verify(MODELS)
        except (ValueError, OSError) as error:
            raise SystemExit(f"Check the speech models: {error}") from None
        command.extend(["--models", str(MODELS), "--python", PYTHON, "--timeout", "180"])
    # Keep the job as the direct child of Docker's init so SIGTERM releases its database lock.
    os.execv(sys.executable, [*command, *sys.argv[1:]])


if __name__ == "__main__":
    main()
