"""Exercise the moving tag with an offline registry stand-in."""

import json
import os
import shlex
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
def test_speech_publish(tmp_path: Path, main: str, speech: str, result: str) -> None:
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
        assert tags.read_text().splitlines() == [f"tag {registry}@{digest} speech"]
    else:
        assert not tags.exists()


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
