"""The demo stays offline even with images restored from Docker archives."""

import subprocess

import pytest

from airsweeper.viewer import demo

INDEX = "sha256:b02c2d1c725da4332d2973e6db2494683686e850f400c1a0cea11eeea7054b37"
# Docker's classic store keeps the platform config ID, not the repository digest.
AMD64 = "sha256:8a0ee226bcad3617b9691d0a05f3b15845b586b035d7a712a281d4cb4306b709"
ARM64 = "sha256:93b2a388b7fd57906c244cc3f1ed1a0e92e14b3a143eb35c16547aa04197afd5"


@pytest.mark.parametrize(
    ("cached", "expected"),
    [
        (AMD64, AMD64),
        (ARM64, ARM64),
        (INDEX, INDEX),
        ("sha256:" + "0" * 64, f"paradedb/paradedb@{INDEX}"),
    ],
)
def test_database_image(monkeypatch: pytest.MonkeyPatch, cached: str, expected: str) -> None:
    monkeypatch.delenv("AIRSWEEPER_DEMO_SIDECAR", raising=False)
    monkeypatch.setenv("DOCKER_HOST", "unix:///example.sock")

    def docker(command: list[str], **kwargs: object) -> str:
        assert command[0] == "docker"
        if command[1:3] == ["image", "inspect"]:
            return cached
        if command[1] == "run":
            assert "--pull=never" in command
            assert command[-1] == expected, "expected the pinned database image"
            return "example"
        if command[1] == "port":
            return "127.0.0.1:5432"
        assert command[1:] == ["rm", "--force", "--volumes", "example"]
        return ""

    monkeypatch.setattr(subprocess, "check_output", docker)
    with demo._server() as (container, _):
        assert container == "example"
