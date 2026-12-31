"""Exercise the moving tag with an offline registry stand-in."""

import json
import os
import subprocess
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
@pytest.mark.parametrize("tag", ["speech", "speech-nvidia", "main"])
def test_speech_publish(tmp_path: Path, main: str, speech: str, result: str, tag: str) -> None:
    if tag == "main":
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
    assert (run.returncode == 0) == (result != "reject"), run.stderr
    tags = tmp_path / "tags"
    if result == "publish":
        assert tags.read_text().splitlines() == [f"tag {registry}@{digest} {tag}"], (
            "wrong speech tag"
        )
    else:
        assert not tags.exists()
