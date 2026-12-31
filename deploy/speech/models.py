"""Prepare a new set of speech models or check it without a network connection."""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen

SOURCES = {
    "cohere": (
        "CohereLabs/cohere-transcribe-2.0",
        "e7a14c47621a0b2f905fe22e42f601ac0e218201",
        "apache-2.0",
    ),
    "ir": (
        "chadouming/cohere-transcribe-2.0-int8-ov",
        "e5a131989f2d1f2a80e09fb50d0092c1d5ec7f75",
        "apache-2.0",
    ),
    "original": (
        "jacktol/whisper-large-v3-finetuned-for-ATC",
        "d82c726fc7021239f28988126005285ee91c338e",
        "mit",
    ),
}
PINS = Path(__file__).with_name("sources.sha256")
ATC = {
    f"atc/openvino_{name}.{suffix}"
    for name in ("encoder_model", "decoder_model", "tokenizer", "detokenizer")
    for suffix in ("xml", "bin")
} | {"atc/config.json", "atc/generation_config.json", "atc/preprocessor_config.json"}


def _pins():
    for line in PINS.read_text().splitlines():
        digest, path = line.split()
        source, name = path.split("/", 1)
        yield source, name, digest


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _download(directory):
    for source, name, digest in _pins():
        repo, revision, _ = SOURCES[source]
        path = directory / ("cohere" if source == "ir" else source) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        url = f"https://huggingface.co/{repo}/resolve/{revision}/{name}"
        with urlopen(url, timeout=120) as response, path.open("xb") as output:
            shutil.copyfileobj(response, output, length=1 << 20)
        if _digest(path) != digest:
            raise ValueError(f"download checksum mismatch: {source}/{name}")


def _inventory(directory):
    files = {}
    for folder in ("cohere", "atc"):
        root = directory / folder
        if root.is_symlink() or not root.is_dir():
            raise ValueError(f"missing or linked model directory: {folder}")
        for path in root.rglob("*"):
            if path.is_symlink() or not (path.is_file() or path.is_dir()):
                raise ValueError("unexpected entry in model directory")
            if path.is_file():
                files[path.relative_to(directory).as_posix()] = _digest(path)
    for source, name, digest in _pins():
        if source != "original" and files.get("cohere/" + name) != digest:
            raise ValueError(f"model checksum mismatch: cohere/{name}")
    if not ATC.issubset(files):
        raise ValueError("incomplete ATC export")
    return json.dumps({"licences": SOURCES, "sha256": files}, sort_keys=True, indent=2) + "\n"


def verify(directory):
    """Check upstream pins and the local export receipt before starting the writer."""
    if (directory / "models.json").read_text() != _inventory(directory):
        raise ValueError("model checksum or licence mismatch")


def prepare(directory):
    """Publish a complete new set, without overwriting an existing installation."""
    if directory.exists():
        raise ValueError("choose a new model directory")
    with TemporaryDirectory(dir=directory.parent) as work:
        stage = Path(work)
        _download(stage)
        subprocess.run(
            [
                "optimum-cli",
                "export",
                "openvino",
                "--model",
                "original",
                "--task",
                "automatic-speech-recognition-with-past",
                "--weight-format",
                "int8",
                "atc",
            ],
            cwd=stage,
            timeout=1800,
            check=True,
        )
        shutil.rmtree(stage / "original")
        (stage / "models.json").write_text(_inventory(stage))
        stage.rename(directory)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "verify"))
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.action == "prepare":
            prepare(args.directory)
        else:
            verify(args.directory)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Model {args.action} failed: {error}\n")
    print("Speech models ready")


if __name__ == "__main__":
    main()
