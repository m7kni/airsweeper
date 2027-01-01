"""Exercise the moving tag with an offline registry stand-in."""

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("main", "speech", "result"),
    [
        ("aa", "a", "publish"),
        ("bb", "a", "stale"),
        ("ab", "a", "reject"),
        ("aa", "b", "reject"),
        ("", "a", "reject"),
    ],
)
@pytest.mark.parametrize("tag", ["speech", "speech-nvidia-test", "speech-nvidia", "main"])
def test_speech_publish(tmp_path: Path, main: str, speech: str, result: str, tag: str) -> None:
    if tag in {"main", "speech-nvidia-test"}:
        result = "reject"

    def image(revision: str) -> dict:
        return {"config": {"Labels": {"org.opencontainers.image.revision": revision * 40}}}

    registry = "ghcr.io/example/invented"
    digest = "sha256:" + "c" * 64
    for tool, script in {
        "docker": """case "$*" in
            *:main) echo "$MAIN" ;;
            *"@$DIGEST") echo "$SPEECH" ;;
            *) exit 1 ;;
        esac""",
        "oras": 'echo "$@" >> "$HOME/tags"',
    }.items():
        path = tmp_path / tool
        path.write_text("#!/bin/sh\n" + script + "\n")
        path.chmod(0o755)
    run = subprocess.run(
        ["just", "speech-promote"],
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "IMAGE": registry,
            "SPEECH_TAG": tag,
            "DIGEST": digest,
            "GITHUB_SHA": "a" * 40,
            "MAIN": json.dumps({str(i): image(rev) for i, rev in enumerate(main)}),
            "SPEECH": json.dumps(image(speech)),
        },
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert (run.returncode == 0) == (result != "reject"), f"{tag}: expected {result}: {run.stderr}"
    tags = tmp_path / "tags"
    if result == "publish":
        assert tags.read_text().splitlines() == [f"tag {registry}@{digest} {tag}"], (
            "wrong speech tag"
        )
    else:
        assert not tags.exists()


@pytest.mark.parametrize("tag", ["speech-nvidia", "speech"])
def test_speech_sources(tmp_path: Path, tag: str) -> None:
    """Build the actual tar files with invented FFmpeg, notice and apt responses."""
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}", "HOME": str(tmp_path), "SPEECH_TAG": tag}

    def run(*args: str) -> None:
        subprocess.run(args, cwd=tmp_path, env=env, check=True, timeout=15)

    for name in ("justfile", "LICENSE", "THIRD_PARTY.md", "README.md", "pyproject.toml", "uv.lock"):
        shutil.copy(name, tmp_path)
    speech = tmp_path / "deploy/speech"
    shutil.copytree("deploy/speech", speech, ignore=shutil.ignore_patterns("__pycache__"))
    (tmp_path / "src").mkdir()
    (tmp_path / "src/worker.py").touch()
    dockerfile = speech / "Dockerfile"
    checksum = hashlib.sha256(b"fixture").hexdigest()
    dockerfile.write_text(
        re.sub(
            r"ADD --checksum=sha256:\w+",
            f"ADD --checksum=sha256:{checksum}",
            dockerfile.read_text(),
        )
    )
    run("git", "init", "-q")
    run(
        "git",
        "add",
        "--",
        "deploy",
        "src",
        "LICENSE",
        "THIRD_PARTY.md",
        "README.md",
        "pyproject.toml",
        "uv.lock",
    )
    run(
        "git",
        "-c",
        "user.name=fixture",
        "-c",
        "user.email=fixture",
        "commit",
        "-qm",
        "fixture",
    )
    for tool, script in {
        "curl": 'while [ "$1" != -o ]; do shift; done; printf fixture > "$2"',
        "docker": "tar -cf - LICENSE",
    }.items():
        path = tmp_path / tool
        path.write_text("#!/bin/sh\nset -eu\n" + script + "\n")
        path.chmod(0o755)
    stale = tmp_path / "dist/speech"
    stale.mkdir(parents=True)
    (stale / "runtime.whl").touch()
    (stale / "model.safetensors").touch()
    run("just", "speech-sources")
    with tarfile.open(tmp_path / "dist/speech-sources.tar") as archive:
        files = {Path(item.name).name: item for item in archive if item.isfile()}
        assert ("debian.tar" in files) == (tag == "speech"), "wrong speech source packages"
        assert "notices.tar" in files
        assert not {"runtime.whl", "model.safetensors"} & files.keys()
        build = archive.extractfile(files["build.tar"])
        assert build is not None
        with tarfile.open(fileobj=build) as sources:
            assert not any(
                name.endswith((".whl", ".safetensors", ".bin")) for name in sources.getnames()
            )
            for name in ("nvidia.lock", "nvidia_runtime.py", "sources.sha256", "runtime.lock"):
                member = sources.extractfile(f"deploy/speech/{name}")
                assert member is not None and member.read() == (speech / name).read_bytes()


BUNDLE_SIGNATURE = "https://sigstore.dev/cosign/sign/v1"


@pytest.mark.parametrize(
    ("predicate", "repository", "hash_digit", "accepted"),
    [
        (BUNDLE_SIGNATURE, "invented", "a", True),
        (BUNDLE_SIGNATURE, "other", "a", False),
        (BUNDLE_SIGNATURE, "invented", "b", False),
        ("cosign container image signature", "invented", "a", False),
        ("https://slsa.dev/provenance/v1", "invented", "a", False),
    ],
)
def test_speech_signature(predicate: str, repository: str, hash_digit: str, accepted: bool) -> None:
    # Cosign v3 verify transforms each verified bundle into a critical section.
    # Run only the workflow's jq command, never its signing or registry steps.
    workflow = Path(".github/workflows/publish.yml").read_text()
    verify = workflow.split("cosign verify ", 1)[1]
    arguments, expression, _ = verify.split("jq ", 1)[1].split("'", 2)
    digest = "sha256:" + "a" * 64
    args = arguments.replace("$IMAGE", "ghcr.io/example/invented").replace("$DIGEST", digest)
    critical = {
        "type": predicate,
        "identity": {"docker-reference": f"ghcr.io/example/{repository}@{digest}"},
        "image": {"docker-manifest-digest": "sha256:" + hash_digit * 64},
    }
    result = subprocess.run(
        ["jq", *shlex.split(args), expression],
        input=json.dumps([{"critical": critical}]),
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    assert result.returncode == (0 if accepted else 1), (
        "unexpected signature verdict: " + result.stdout + result.stderr
    )
