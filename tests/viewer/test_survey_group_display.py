"""Follow the same invented survey from the catalogue and the viewer to its sources."""

from starlette.testclient import TestClient

from airsweeper import cli, config, web
from airsweeper.storage import Folder
from tests.test_program import data, finish
from tests.viewer.test_edits import World, world
from tests.viewer.test_survey_groups import survey

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["data", "world"]


def test_survey_group_display(world: World, data: Folder) -> None:
    folder = survey(world.folder / "survey")
    with TestClient(
        web.create_app(folder, config.Config()), "http://localhost", client=("127.0.0.1", 50000)
    ) as old:
        answer = old.get("/api/groups").raise_for_status().json()
        (group,) = answer["groups"]
        expected = {
            row["centre_hz"]: old.get(f"/api/signals/{row['id']}").json()["observations"]
            for row in group["signals"]
        }
    assert (answer["total"], answer["ungrouped"], group["size"]) == (1, 1, 2)
    client = world.browser()
    path = "/api/v1/unknown/survey"

    def publish(source: Folder) -> str:
        args = ["viewer", "import-sweep", str(source.root), "--config", str(world.config)]
        assert cli.main(args) == 0
        return client.get("/api/v1/sweep").json()["snapshot"]["id"]

    snapshot = publish(folder)
    response = client.get(path)
    assert response.status_code == 200, "Missing survey groups on Unknown signals"
    page = response.json()
    saved = page["survey"]
    assert saved["snapshot"] == snapshot
    assert (saved["total"], saved["ungrouped"]) == (answer["total"], answer["ungrouped"])
    (card,) = page["groups"]
    assert card["number"] == group["id"] and card["size"] == group["size"]
    assert card["signature"] == group["signature"]
    assert card["frequencies"] == sorted(expected)
    params = {"snapshot": snapshot, "number": card["number"]}
    detail = client.get(path, params=params).raise_for_status().json()
    members = detail["groups"][0]["signals"]
    assert [member["hz"] for member in members] == sorted(expected)
    for member in members:
        base = f"/api/v1/sweep/{snapshot}"
        history = client.get(f"{base}/signals/{member['key']}").raise_for_status().json()
        assert history["signal"]["hz"] == member["hz"]
        (visit,) = history["visits"]
        source = client.get(f"{base}/sources/{visit['recording']}").raise_for_status().json()
        assert [(p["peak"], p["hz"]) for p in source["peaks"] if p["signal"] == member["key"]] == [
            (str(o["id"]), o["centre_hz"]) for o in expected[member["hz"]]
        ]

    # Publishing a different survey must not rewrite pinned links. An identical replay
    # makes the original snapshot current again, not a second copy of its groups.
    finish(data)
    other = publish(data)
    assert other != snapshot
    assert client.get(path).json()["groups"] == []
    assert client.get(path, params=params).json() == detail
    assert publish(folder) == snapshot
    assert client.get(path).json() == page
    assert client.get(path, params=params).json() == detail
    assert client.get(path, params={"number": card["number"]}).status_code == 400
    assert client.get(path, params={**params, "snapshot": other}).status_code == 404
