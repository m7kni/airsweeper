"""Install the private NVIDIA speech runtime and one Cohere model, or reuse a checked set."""

import argparse
import json
import os
import re
import subprocess
from importlib.metadata import distributions
from pathlib import Path
from tempfile import TemporaryDirectory

import models

LOCK = Path(__file__).with_name("nvidia.lock")
PYTHON = "/opt/model/bin/python3.12"
VOLUME = Path("/models")
TERMS = """Read and accept the NVIDIA licence agreements and component supplements before setup:
CUDA Toolkit, including NVSHMEM: https://docs.nvidia.com/cuda/archive/13.2.2/eula/index.html
cuDNN: https://docs.nvidia.com/deeplearning/cudnn/backend/latest/reference/eula.html
cuSPARSELt: https://docs.nvidia.com/cuda/cusparselt/license.html
Keep the downloaded packages private. The Cohere weights use Apache 2.0."""

# Exercise the native alignment extension, not just the Python import. No card or weights needed.
ALIGNMENT = """
import sys
sys.path.insert(0, sys.argv[1])
import accelerate, torch, transformers
from torchaudio.functional import forced_align, merge_tokens
if sys.version_info[:3] != (3, 12, 16) or not torch.version.cuda:
    sys.exit(1)
labels, scores = forced_align(torch.zeros(1,1,2), torch.tensor([[1]]))
if not merge_tokens(labels[0], scores[0]):
    sys.exit(1)
"""


def _private(directory):
    info = directory.lstat()
    if (
        directory.is_symlink()
        or not directory.is_dir()
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise ValueError("expected a private directory owned by the worker (mode 700)")


def _receipt(directory):
    files = models.checksums(directory, ("packages",))
    expected = sorted(re.findall(r"^([\w.-]+==\S+)", LOCK.read_text(), re.MULTILINE))
    installed = []
    for dist in distributions(path=[str(directory / "packages")]):
        name = re.sub(r"[-_.]+", "-", dist.name or "").lower()
        installed.append(f"{name}=={dist.version}")
    if not expected or sorted(installed) != expected:
        raise ValueError("NVIDIA package versions do not match this image; prepare a new volume")
    return json.dumps({"sha256": files, "lock": models._digest(LOCK)}, sort_keys=True)


def _probe(directory, python):
    try:
        subprocess.run(
            [python, "-I", "-B", "-c", ALIGNMENT, str(directory / "packages")],
            check=True,
            timeout=120,
            capture_output=True,
        )
    except subprocess.SubprocessError:
        raise ValueError("NVIDIA runtime failed the CUDA and torchaudio alignment check") from None


def verify(volume, model, python):
    """Verify the local receipt, every package version and the upstream pins before importing."""
    _private(volume)
    directory = volume / "current"
    if not directory.exists():
        raise ValueError("missing NVIDIA runtime; run the private setup command first")
    _private(directory)
    models.verify(directory, "nvidia", model)
    receipt = directory / "runtime.json"
    if receipt.is_symlink() or not receipt.is_file() or receipt.read_text() != _receipt(directory):
        raise ValueError("NVIDIA runtime checksum mismatch; prepare a new volume")
    _probe(directory, python)
    return directory


def prepare(volume, model):
    """Publish only a complete, tested set. Leave a previous installation untouched."""
    _private(volume)
    current = volume / "current"
    if current.exists() or current.is_symlink():
        verify(volume, model, PYTHON)
        return
    with TemporaryDirectory(dir=volume) as work:
        stage = Path(work) / "set"
        models.prepare(stage, "nvidia", model)
        subprocess.run(
            [
                "uv",
                "pip",
                "install",
                "--no-config",
                "--no-cache",
                "--no-python-downloads",
                "--python",
                PYTHON,
                "--target",
                str(stage / "packages"),
                "--only-binary",
                ":all:",
                "--require-hashes",
                "-r",
                str(LOCK),
            ],
            env={"PATH": os.environ["PATH"], "HOME": work, "TMPDIR": work},
            check=True,
            timeout=7200,
        )
        (stage / "runtime.json").write_text(_receipt(stage))
        _probe(stage, PYTHON)
        stage.rename(current)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=TERMS,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    parser.add_argument(
        "--accept-nvidia-licences", action="store_true", help="I accept the agreements listed below"
    )
    parser.add_argument("--model", choices=models.MODELS, default=models.FULL)
    args = parser.parse_args()
    if not args.accept_nvidia_licences:
        parser.error(f"{TERMS}\nOnly if you agree, pass --accept-nvidia-licences")
    if not os.getuid():
        parser.error("run as the non-root worker account")
    os.umask(0o077)
    try:
        prepare(VOLUME, args.model)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"NVIDIA setup failed: {error}\n")
    print("NVIDIA runtime and model ready")


if __name__ == "__main__":
    main()
