"""Compare detector evidence on the recording page and a published survey."""

import json
from contextlib import closing

from starlette.testclient import TestClient

from airsweeper.catalogue import Catalogue
from airsweeper.config import Config
from airsweeper.storage import Folder
from airsweeper.viewer.import_sweep import main
from airsweeper.web.app import create_app
from tests.test_catalogue import recording
from tests.test_program import data, finish
from tests.viewer.test_edits import World, world

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["data", "world"]


def scene(folder: Folder) -> None:
    finish(folder)
    with closing(Catalogue(folder.catalogue)) as catalogue:
        db = catalogue.db
        # A slice fault with no candidate, a channel fault also in evidence, and
        # a detector switched off. Unknown names and free text are not labels.
        errors = ["ofdm: /private-marker/file", "pocsag: TimeoutError", "private-marker: crash"]
        db.execute(
            "UPDATE analysis SET errors=?,turned_off=?,not_examined=3",
            (json.dumps(errors), '["flex", "private-marker"]'),
        )
        db.execute("""INSERT INTO evidence(observation,detector,version,facts,error)
            SELECT min(id),'pocsag',1,'{}','TimeoutError' FROM observation""")
        recording(catalogue, 2)


def test_slice_outcomes(world: World, data: Folder) -> None:
    scene(data)
    with TestClient(create_app(data, Config()), "http://localhost") as old:
        one = old.get("/api/recordings/1").raise_for_status().json()
    assert "flex" in one["turned_off"] and "pocsag: TimeoutError" in one["errors"]
    viewer = world.browser()
    answers = []
    for _ in range(2):
        assert main([str(data.root), "--config", str(world.config)]) == 0
        snapshot = viewer.get("/api/v1/sweep").json()["snapshot"]["id"]
        url = f"/api/v1/sweep/{snapshot}/outcomes"
        response = viewer.get(url)
        assert response.status_code == 200, "missing survey detector outcomes"
        result = response.json()
        answers.append(result)
        assert result["not_examined"] == one["not_examined"] == 3
        assert result["centre_hz"] == one["centre_hz"]
        with closing(Catalogue(data.catalogue)) as catalogue:
            expected = catalogue.db.execute(
                """SELECT usable_hz,gain,floor_db,clip FROM recording r
                LEFT JOIN analysis a ON a.recording=r.id ORDER BY r.centre_hz,r.start,r.id"""
            ).fetchall()
        measurements = world.pg.execute(
            """SELECT usable_hz,gain,floor_db,clip FROM viewer_derived.sweep_plan
            WHERE sweep=%s ORDER BY position""",
            (snapshot,),
        ).fetchall()
        assert measurements == [tuple(row) for row in expected]
        assert measurements[0][2] is not None and measurements[1][2:] == (None, None)
        rows = {r["detector"]: r for r in result["outcomes"]}
        assert rows["carrier"]["state"] == "ran" and rows["carrier"]["count"] >= 1
        # A steady narrow carrier qualifies for the AM check but has no voice.
        assert (rows["am-voice"]["state"], rows["am-voice"]["count"]) == ("ran", 0)
        assert rows["flex"]["state"] == "disabled"
        assert rows["ofdm"]["stage"] == "slice" and rows["ofdm"]["fault"] == "other"
        assert rows["pocsag"] == {
            "detector": "pocsag",
            "stage": "channel",
            "state": "failed",
            "count": 1,
            "fault": "timeout",
        }
        pending = viewer.get(url, params={"slice": 2}).json()
        assert pending["not_examined"] is None
        assert {r["state"] for r in pending["outcomes"]} == {"not examined"}
        assert {r["detector"] for r in pending["outcomes"]} == set(rows)
        assert viewer.get(url, params={"slice": 3}).status_code == 404
        saved = world.pg.execute(
            "SELECT row_to_json(o) FROM viewer_derived.sweep_outcome o WHERE sweep=%s", (snapshot,)
        ).fetchall()
        assert len(saved) == 2 * len(rows)
        for private in ("private-marker", "TimeoutError"):
            assert private not in str(saved) and private not in response.text
    assert answers[0] == answers[1]

    summary = viewer.get(f"{url}/summary", params={"fault": "timeout"}).raise_for_status().json()
    assert summary["total"] == 2
    by_detector = {row["detector"]: row for row in summary["detectors"]}
    assert by_detector["pocsag"] == {
        "detector": "pocsag",
        "stage": "channel",
        "recorded": 2,
        "ran": 0,
        "found": 0,
        "failed": 1,
        "disabled": 0,
        "not_examined": 1,
        "total_count": 1,
        "faults": ["timeout"],
    }
    assert "ofdm" not in by_detector
    hits = viewer.get(f"{url}/summary", params={"state": "found"}).raise_for_status().json()
    assert "carrier" in {row["detector"] for row in hits["detectors"]}
    assert "am-voice" not in {row["detector"] for row in hits["detectors"]}

    affected = (
        viewer.get(f"{url}/slices", params={"detector": "pocsag", "state": "not examined"})
        .raise_for_status()
        .json()
    )
    assert [(row["position"], row["state"], row["fault"]) for row in affected["slices"]] == [
        (2, "not examined", None),
    ]
    assert affected["after"] is None
    assert viewer.get(f"{url}/slices", params={"state": "failed"}).status_code == 400
