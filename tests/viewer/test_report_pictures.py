"""Compare filtered viewer reports and pictures with the invented harvest."""

import io
import json
import os
from pathlib import Path

import pytest
from PIL import Image
from starlette.testclient import TestClient

from airsweeper import listen_search
from airsweeper.viewer import create_app
from tests.viewer.data import pictures, servers
from tests.viewer.data import report_pictures as data
from tests.viewer.test_app import settings

REPORTS = "/api/v1/messages"
GALLERY = REPORTS + "/pictures"


@pytest.mark.skipif(os.getenv("TEST_PARADEDB") != "1", reason="needs the disposable ParadeDB")
def test_report_gallery_matches_harvest(tmp_path: Path) -> None:
    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
        listen_search.initialise(pg)
        recording = data.load(pg, tmp_path)
        reader = servers.reader(pg, dsn)
        pictures.catalogue(dsn, reader)
        with TestClient(
            create_app(settings(tmp_path, pictures.ROOT, reader)), "http://localhost"
        ) as new:
            for high, newest in ((data.HIGH, 11), (data.HIGH - 1, 10), (data.LOW, 10)):
                bounds = data.bounds(high)
                expected = [
                    (data.stamp(i), data.HIGH if i == 11 else data.LOW)
                    for i in range(newest, 1, -1)
                ]
                filter_ = {
                    "from": bounds["from"], "to": bounds["to"], "types": [bounds["type"]],
                    "frequencies": [{"low": data.LOW, "upto": high}],
                    "recordings": [recording], "checked_clear": True, "message_group": "reports",
                }  # fmt: skip
                params = {"filter": json.dumps(filter_)}
                reports = new.get(REPORTS, params=params)
                assert reports.status_code == 200
                assert "pictures" not in reports.json(), "the existing Messages contract changed"
                assert [
                    (item["t"], item["freq_hz"]) for item in reports.json()["items"]
                ] == expected

                # The gallery uses the filter and marker, not the contents of a short report page.
                short = new.get(REPORTS, params=params | {"limit": "1"}).json()
                assert [item["t"] for item in short["items"]] == [expected[0][0]]
                reply = new.get(GALLERY, params=params | {"marker": short["marker"]})
                assert reply.status_code == 200, reply.text
                gallery = reply.json()["items"]
                assert [(item["t"], item["frequency"]) for item in gallery] == expected[:8]
                for current in gallery:
                    assert current["type"] == "lrpt" and current["recording"] == recording
                assert ".png" not in reply.text
                if high != data.HIGH:
                    continue

                for second, current in zip(range(11, 3, -1), gallery, strict=True):
                    new_image = new.get(f"/api/v1/pictures/{recording}/{current['key']}/image")
                    if second == data.MISSING:
                        assert new_image.status_code == 404
                    else:
                        assert new_image.status_code == 200
                        with Image.open(io.BytesIO(new_image.content)) as pixels:
                            assert pixels.size == (data.WIDTH, data.HEIGHT)
                            assert (
                                pixels.tobytes()
                                == bytes((second, 27, 173)) * data.WIDTH * data.HEIGHT
                            )

                newest_key = gallery[0]["key"]

            standalone = new.get("/api/v1/pictures").json()["items"]
            assert {item["t"] for item in standalone} >= {data.stamp(i) for i in (12, 13, 14, 20)}
            assert (
                new.get(GALLERY, params={"filter": '{"message_group":"reports"}'}).status_code
                == 400
            )
            assert new.get(GALLERY, params={"filter": '{"checked_clear":true}'}).status_code == 400

            # A stale catalogue must not make a withdrawn frame appear in reports or open its file.
            pg.execute("UPDATE radio.event SET encrypted=true WHERE event_key=%s", (newest_key,))
            withdrawn = new.get(GALLERY, params={"filter": json.dumps(filter_ | {
                "frequencies": [{"low": data.LOW, "upto": data.HIGH}],
            })})  # fmt: skip
            assert withdrawn.status_code == 200
            assert [item["t"] for item in withdrawn.json()["items"]] == [
                data.stamp(i) for i in range(10, 2, -1)
            ]
            assert new.get(f"/api/v1/pictures/{recording}/{newest_key}/image").status_code == 404
