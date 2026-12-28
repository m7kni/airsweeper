"""The demo stays offline even with images restored from Docker archives."""

import subprocess

import pytest

from airsweeper.viewer import demo

INDEX = "sha256:1dd713d6ea329e63ff60cff28c910162909aa59b4fc233b074bfeabd850fbf4c"
# Docker's classic store keeps the platform config ID, not the repository digest.
AMD64 = "sha256:acb08ed0684383eade6e6524b0dc081f6a04de4266d40c593d69572013854552"
ARM64 = "sha256:57e5b344a4d656b3a653c606834d98f77ec52759fee7c4bf391982c81f855572"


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
