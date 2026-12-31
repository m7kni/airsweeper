"""Old media bookmarks on a public catalogue must not identify private items."""

import pytest
from starlette.testclient import TestClient

from airsweeper.config import Config
from airsweeper.storage import Folder
from airsweeper.web import create_app


@pytest.mark.parametrize(
    ("path", "screen", "snapshot"),
    [
        ("/api/conversations/{}.mp3", "Calls", ""),
        ("/api/messages/pictures/{}.png", "Pictures", ""),
        ("/api/messages/pictures/{}.png", "Pictures", "unavailable.db"),
    ],
)
def test_disabled_media_moved(tmp_path, monkeypatch, path, screen, snapshot):
    monkeypatch.setenv("AIRSWEEPER_MESSAGES", snapshot)
    monkeypatch.delenv("AIRSWEEPER_PICTURES", raising=False)
    with TestClient(create_app(Folder(tmp_path), Config()), "http://localhost") as client:
        for key in ("a" * 64, "invented"):
            reply = client.get(
                path.format(key), params={"words": "private-example"}, follow_redirects=False
            )
            assert reply.status_code == 404 and "location" not in reply.headers
            error = reply.json()["error"]
            assert "moved" in error.lower()
            assert "viewer" in error.lower() and screen in error
            assert key not in reply.text and "private-example" not in reply.text
