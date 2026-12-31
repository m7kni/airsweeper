"""Rename saved searches through HTTP against an invented, disposable catalogue."""

from dataclasses import replace
from uuid import uuid4

from jsonschema import Draft202012Validator
from starlette.testclient import TestClient

from tests.viewer.test_edits import World, world

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]

SAVED = "/api/v1/edits/saved-searches"
CHANGES = "/api/v1/changes"


def create(client: TestClient, **fields) -> dict:
    reply = client.post(SAVED, json=fields)
    assert reply.status_code == 201, reply.text
    return reply.json()["saved"]


def test_rename_keeps_address_and_history_can_undo(world: World) -> None:
    client = world.browser()
    filters = {"q": ["fog", "rain"], "type": ["message"], "extra": []}
    before = create(client, name="Weather", filters=filters, sort="oldest")
    path = f"{SAVED}/{before['id']}"
    asked = {"name": "  Weather notes  ", "previous": client.get(path).json()}
    response = client.post(path + "/rename", json=asked)
    assert response.status_code == 200, response.text
    result = response.json()
    after = {"id": before["id"], "name": "Weather notes", "filters": filters, "sort": "oldest"}
    assert result["saved"] == client.get(path).json() == after
    assert client.get(SAVED).json()["searches"] == [after]

    history = client.get(f"{CHANGES}/{result['id']}").json()
    assert history == {key: value for key, value in result.items() if key != "saved"}
    [entry] = history["changes"]
    assert (entry["kind"], entry["subject"], entry["result"]) == (
        "saved_search",
        before["id"],
        "done",
    )
    assert entry["before"] == {"name": "Weather", "filters": filters, "sort": "oldest"}
    assert entry["after"] == entry["before"] | {"name": "Weather notes"}
    undone = client.post(f"{CHANGES}/{result['id']}/undo", json={})
    assert undone.status_code == 200, undone.text
    assert client.get(path).json() == before

    # Check the description served to clients against this real request and reply.
    document = client.get("/api/v1/openapi.json").json()
    spec = document["paths"][SAVED + "/{id}/rename"]["post"]
    validator = Draft202012Validator(document)
    validator.evolve(schema=spec["requestBody"]["content"]["application/json"]["schema"]).validate(
        asked
    )
    validator.evolve(
        schema=spec["responses"]["200"]["content"]["application/json"]["schema"]
    ).validate(result)


def test_rename_requires_the_exact_previous_value(world: World) -> None:
    client = world.browser()
    before = create(client, name="Weather", filters={"q": ["fog", "rain"]})
    path = f"{SAVED}/{before['id']}"
    previous = {key: value for key, value in before.items() if key != "id"}
    history = client.get(CHANGES).json()
    for difference in (
        {"name": " Weather "},
        {"filters": {"q": ["rain", "fog"]}},
        {"sort": "oldest"},
    ):
        rejected = client.post(
            path + "/rename", json={"name": "Later", "previous": previous | difference}
        )
        assert (rejected.status_code, rejected.json()["error"]["code"]) == (
            409,
            "changed_meanwhile",
        )
    assert client.get(path).json() == before
    assert client.get(CHANGES).json() == history

    # The optional id may be omitted; a null sort still belongs in the snapshot.
    change = {"name": "Later", "previous": previous}
    done = client.post(path + "/rename", json=change)
    assert done.status_code == 200, done.text
    after = before | {"name": "Later"}
    assert done.json()["saved"] == after
    history = client.get(CHANGES).json()
    # Even if the proposed name is now current, the old snapshot must fail.
    stale = client.post(path + "/rename", json=change)
    assert (stale.status_code, stale.json()["error"]["code"]) == (409, "changed_meanwhile")
    assert client.get(path).json() == after
    assert client.get(CHANGES).json() == history


def test_rename_rejects_invalid_input_without_writing(world: World) -> None:
    client = world.browser()
    before = create(client, name="Weather", filters={})
    path = f"{SAVED}/{before['id']}"
    asked = {"name": "Later", "previous": before}
    history = client.get(CHANGES).json()
    for payload, code in (
        ({"name": "Later"}, "bad_rename"),
        (asked | {"name": "   "}, "bad_name"),
        (asked | {"name": "x" * 121}, "bad_name"),
        (asked | {"previous": {"name": "Weather", "filters": {}}}, "bad_previous"),
        (asked | {"previous": before | {"filters": {"q": "fog"}}}, "bad_filter"),
        (asked | {"previous": before | {"id": str(uuid4())}}, "bad_id"),
    ):
        response = client.post(path + "/rename", json=payload)
        assert (response.status_code, response.json()["error"]["code"]) == (400, code)
    assert client.get(path).json() == before
    assert client.get(CHANGES).json() == history


def test_rename_of_deleted_search_does_not_recreate_it(world: World) -> None:
    client = world.browser()
    before = create(client, name="Weather", filters={})
    path = f"{SAVED}/{before['id']}"
    deleted = client.request("DELETE", path, json=before)
    assert deleted.status_code == 200, deleted.text
    history = client.get(CHANGES).json()
    missing = client.post(path + "/rename", json={"name": "Later", "previous": before})
    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "no_saved_search")
    assert client.get(SAVED).json()["searches"] == []
    assert client.get(CHANGES).json() == history


def test_rename_is_not_available_to_a_read_only_viewer(world: World) -> None:
    writer = world.browser()
    before = create(writer, name="Weather", filters={})
    history = writer.get(CHANGES).json()
    world.settings = replace(world.settings, edit_dsn="")
    reader = world.browser()
    path = f"{SAVED}/{before['id']}"
    assert reader.get(path).json() == before
    refused = reader.post(path + "/rename", json={"name": "Later", "previous": before})
    assert (refused.status_code, refused.json()["error"]["code"]) == (403, "read_only")
    assert writer.get(path).json() == before
    assert writer.get(CHANGES).json() == history
