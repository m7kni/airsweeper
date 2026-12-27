"""Picture ingest, disclosure and guarded file delivery through the viewer API."""

from __future__ import annotations

import io
import os
from pathlib import Path
from uuid import uuid4

import pytest
from PIL import Image
from starlette.testclient import TestClient

from airsweeper import listen_search
from airsweeper.viewer import create_app
from tests.viewer.data import pictures, servers
from tests.viewer.test_app import settings


@pytest.mark.skipif(os.getenv("TEST_PARADEDB") != "1", reason="needs the disposable ParadeDB")
def test_pictures(tmp_path: Path) -> None:
    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
        listen_search.initialise(pg)
        made = pictures.load(pg, tmp_path, bad_files=True)
        reader = servers.reader(pg, dsn)
        with TestClient(
            create_app(settings(tmp_path, pictures.ROOT, reader)), "http://localhost"
        ) as client:
            assert client.get("/api/v1/pictures").json()["items"] == []
            pictures.catalogue(dsn, reader)
            route = made.url("1.1")
            gallery = client.get("/api/v1/pictures")
            assert gallery.status_code == 200
            assert {item["key"] for item in gallery.json()["items"]} == {
                key for version, key in made.keys.items() if version not in {"unchecked", "portal"}
            }
            assert made.filenames["1.1"] not in gallery.text and pictures.MEMO not in gallery.text
            runs = client.get(route)
            assert runs.status_code == 200
            items = {item["version"]: item for item in runs.json()["items"]}
            assert items["1.1"] == {
                "t": "2025-10-25T21:00:10.000000Z",
                "source": "meteor_hrpt",
                "frequency": 123_450_000,
                "width": 640,
                "height": 384,
                "frames": 30,
                "lines": [pictures.MARK],
                "key": made.keys["1.1"],
                "recording": made.recording,
                "channel": 1,
                "version": "1.1",
            }
            assert items["1.2"]["frames"] == 31
            assert items["2.0"]["channel"] == 2
            assert items["doubtful"]["lines"] is None  # bad offsets never become links
            assert made.filenames["1.1"] not in runs.text and pictures.MEMO not in runs.text

            images = [
                client.get(route + "/image", params={"view": view})
                for view in ("colour", "light", "heat")
            ]
            assert len({image.content for image in images}) == 3
            for reply in images:
                assert reply.status_code == 200 and reply.headers["content-type"] == "image/png"
                assert pictures.MEMO.encode() not in reply.content
                with Image.open(io.BytesIO(reply.content)) as clean:
                    assert clean.size == (640, 384) and not clean.info
                    clean.load()
            with Image.open(io.BytesIO(images[0].content)) as clean:
                assert clean.getpixel((0, 0)) == (0, 0, 0)  # the hidden RGB was not revealed
            assert client.get(made.url("1.2") + "/image").content != images[0].content
            detail = f"/api/v1/items/{made.keys['1.1']}"
            within = {"recording": made.recording}
            assert made.filenames["1.1"] not in client.get(detail, params=within).text
            assert (
                client.get(detail + "/media", params=within).json()["pictures"]["state"]
                == "available"
            )

            for version, status in (
                ("broken", 422),
                ("jpeg", 422),
                ("large", 422),
                ("dimensions", 422),
                ("link", 403),
                ("unchecked", 404),
                ("portal", 404),
            ):
                reply = client.get(made.url(version) + "/image")
                assert reply.status_code == status, (version, reply.text)
                assert made.filenames[version] not in reply.text and str(tmp_path) not in reply.text
            wrong_recording = route.replace(made.recording, uuid4().hex)
            assert client.get(wrong_recording + "/image").status_code == 404
            with TestClient(create_app(settings(tmp_path, dsn=reader)), "http://localhost") as off:
                assert off.get(route + "/image").json()["error"]["code"] == "no_folder"
                assert off.get("/api/v1/pictures").status_code == 200
                assert off.get(detail, params=within).status_code == 200

            # Withdraw a row in the source; on the next read, the stale index cannot serve it.
            pg.execute(
                "UPDATE radio.event SET encrypted=true WHERE event_key=%s", (made.keys["1.1"],)
            )
            assert client.get(route + "/image").status_code == 404
            pg.execute("DELETE FROM radio.recording WHERE uid=%s", (made.recording,))
            pictures.catalogue(dsn, reader)
            assert client.get("/api/v1/pictures").json()["items"] == []
            assert pg.execute("SELECT count(*) FROM viewer_derived.picture").fetchone() == (0,)
