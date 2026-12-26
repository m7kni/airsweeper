"""The state of the media folders in the health reply. Every folder is made up."""

from __future__ import annotations

import asyncio
import os
import threading
import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from airsweeper.viewer import create_app, storage
from tests.viewer.test_app import settings

FOLDERS = """copies = "copies"
[viewer.roots.audio]
prefix = "/old/audio"
folder = "audio"
[viewer.roots.clips]
prefix = "/old/clips"
folder = "clips"
"""


def _states(client: TestClient) -> dict[str, str]:
    reply = client.get("/api/v1/health")
    assert "/old" not in reply.text
    return {name: part["state"] for name, part in reply.json()["files"].items()}


def test_folders_come_and_go(tmp_path: Path) -> None:
    with TestClient(create_app(settings(tmp_path, FOLDERS)), "http://localhost") as client:
        offline = {"audio": "offline", "clips": "offline", "copies": "offline"}
        assert _states(client) == offline

        for name in offline:
            (tmp_path / name).mkdir()
        # An empty media folder is where a share should be. An empty copies folder is ready.
        assert _states(client) == offline | {"copies": "available"}

        (tmp_path / "audio" / "example.mp3").touch()
        (tmp_path / "clips").rmdir()
        (tmp_path / "clips").touch()
        assert _states(client) == offline | {"audio": "available", "copies": "available"}


@pytest.mark.skipif(os.getuid() == 0, reason="root can write to any folder")
def test_copies_must_be_writable(tmp_path: Path) -> None:
    (tmp_path / "copies").mkdir(mode=0o500)
    with TestClient(create_app(settings(tmp_path, FOLDERS)), "http://localhost") as client:
        assert _states(client)["copies"] == "offline"


def test_a_share_that_hangs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()
    scandir = os.scandir

    def hang(path):
        if Path(path).name == "audio":
            release.wait(20)
        return scandir(path)

    for name in ("audio", "clips"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "example").touch()
    monkeypatch.setattr(os, "scandir", hang)
    found = settings(tmp_path, FOLDERS)

    def states() -> dict[str, str]:
        return {name: part["state"] for name, part in asyncio.run(storage.report(found)).items()}

    try:
        for _ in range(2):
            started = time.monotonic()
            assert states() == {"audio": "offline", "clips": "available", "copies": "offline"}
            assert time.monotonic() - started < 5
        assert sum(thread.name.endswith("(_look)") for thread in threading.enumerate()) == 1
    finally:
        release.set()
    end = time.monotonic() + 5
    while states()["audio"] != "available":
        assert time.monotonic() < end, "the share did not come back"
