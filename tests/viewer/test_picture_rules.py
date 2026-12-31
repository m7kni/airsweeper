"""Shared satellite picture contracts at the two HTTP readers."""

from __future__ import annotations

import hashlib
import io
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from PIL import Image, PngImagePlugin
from starlette.testclient import TestClient

from airsweeper import listen_search, listen_store
from airsweeper.config import Config
from airsweeper.storage import Folder
from airsweeper.viewer import create_app
from airsweeper.web import create_app as create_catalogue
from airsweeper.web import message_feed
from tests.viewer.data import Recording, pictures, servers
from tests.viewer.test_app import settings


def test_viewer_without_snapshot_publisher() -> None:
    # Use a fresh interpreter so previous imports cannot mask the dependency.
    process = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; sys.modules['airsweeper.web.message_feed'] = None; "
                "from airsweeper.viewer import api; api.discover()"
            ),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert process.returncode == 0, process.stderr


@pytest.mark.skipif(os.getenv("TEST_PARADEDB") != "1", reason="needs the disposable ParadeDB")
def test_satellite_picture_parity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "pictures"
    root.mkdir(mode=0o700)
    raster = io.BytesIO()
    colour = (19, 41, 97)
    with Image.new("RGB", (2, 1), colour) as image:
        hidden = PngImagePlugin.PngInfo()
        hidden.add_text("Comment", "Example private caption")
        image.save(raster, "PNG", pnginfo=hidden)
    payload = raster.getvalue()
    filename = hashlib.sha256(payload).hexdigest() + ".png"
    target = root / filename
    target.write_bytes(payload)
    target.chmod(0o600)

    capture = Recording(
        "example-picture-pass", "Example receiver", datetime(2025, 1, 1, tzinfo=UTC), 123_450_000
    )
    decoded = {
        "type": "lrpt",
        "variant": "meteor_m2-x_lrpt",
        "image": filename,
        "width": 2,
        "height": 1,
        "frames_in_run": 3,
    }
    report = {
        "decoder": "packet-lrpt",
        "decoder_version": "a" * 64,
        "passed": True,
        "check": "CCSDS Reed-Solomon (255,223)",
        "decoded": decoded,
    }
    for second, change in enumerate(
        (
            {},
            {"decoded": decoded | {"variant": "meteor_hrpt"}},
            {"decoded": decoded | {"image": "../" + filename}},
            {"decoded": decoded | {"frames_in_run": 2}},
            {"decoded": decoded | {"protected": True}},
            {"check": "unchecked example"},
            {"passed": False},
        ),
        start=1,
    ):
        capture.add("messages", "lrpt", second, channel=0, **(report | change))
    source = tmp_path / "harvest.db"
    with listen_store.run(source, {}, program="harvest") as (db, run):
        listen_store.insert(db, run, tmp_path, capture.rows, capture.source)

    def read_pixels(response):
        assert response.status_code == 200
        with Image.open(io.BytesIO(response.content)) as clean:
            assert clean.format == "PNG" and clean.size == (2, 1) and not clean.info
            assert clean.getpixel((1, 0)) == colour

    feed = tmp_path / "messages.db"
    message_feed.local(source, feed)
    monkeypatch.setenv("AIRSWEEPER_MESSAGES", str(feed))
    monkeypatch.setenv("AIRSWEEPER_PICTURES", str(root))
    when = "2025-01-01T00:00:01.000000Z"
    with TestClient(create_catalogue(Folder(tmp_path), Config()), "http://localhost") as client:
        page = client.get("/api/messages")
        assert page.status_code == 200
        [old] = page.json()["pictures"]
        assert old["utc"] == when and old["picture"] == filename
        assert old["fields"] == {"width": 2, "height": 1, "frames_in_run": 3}
        read_pixels(client.get(f"/api/messages/pictures/{filename}"))

    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
        listen_search.initialise(pg)
        listen_search.sync(pg, source)
        reader = servers.reader(pg, dsn)
        pictures.catalogue(dsn, reader)
        with TestClient(
            create_app(settings(tmp_path, pictures.ROOT, reader)), "http://localhost"
        ) as client:
            page = client.get("/api/v1/pictures")
            assert page.status_code == 200 and filename not in page.text
            [new] = page.json()["items"]
            assert new["t"] == when and new["source"] == "meteor_m2-x_lrpt"
            assert (new["width"], new["height"], new["frames"]) == (2, 1, 3)
            read_pixels(client.get(f"/api/v1/pictures/{new['recording']}/{new['key']}/image"))
