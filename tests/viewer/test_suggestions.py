"""Review invented candidates through the file command and the viewer."""

import json

from airsweeper import cli
from tests.test_suggest_names import CLEAR, FIRST, MISSING, TIED, proposals
from tests.viewer.data.suggestions import CHANNEL, GROUP, RADIO, candidate, targets
from tests.viewer.test_edits import World, change, world

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]

PATH = "/api/v1/edits/suggestions"


def import_file(world: World, rows, *, mode=0o600, version=1):
    path = world.folder / "suggestions.json"
    path.write_text(json.dumps({"version": version, "suggestions": rows}))
    path.chmod(mode)
    return cli.main(["viewer", "import-suggestions", str(path), "--config", str(world.config)])


def test_manual_choice_and_undo(world: World) -> None:
    assert import_file(world, targets()) == cli.OK
    client = world.browser()
    assert client.get("/api/v1/edits/names").json() == {"names": []}
    assert client.get("/api/v1/changes").json()["changes"] == []
    queue = client.get(PATH).json()["suggestions"]
    assert [one["subject"] for one in queue] == [CHANNEL, GROUP, RADIO]
    assert queue[0]["count"] == 2 and queue[0]["possible"] == "EX Lantern"
    assert "candidates" not in queue[0]
    found = client.get(PATH, params={"subject": CHANNEL}).json()["suggestions"][0]
    first, second = found["candidates"]
    assert first == candidate() | {"id": first["id"], "context_only": False}
    reply = client.post(PATH + "/" + second["id"], json={"action": "accept", "value": "EX New"})
    assert reply.status_code == 200, reply.text
    assert world.edits() == [("name", CHANNEL, "EX New", None)]
    assert client.get(PATH, params={"subject": CHANNEL}).json()["suggestions"] == []
    matched = client.get(PATH, params={"match": ["channel:dmr:451000400", GROUP]}).json()
    assert [(s["subject"], s["name"]) for s in matched["suggestions"]] == [
        (CHANNEL, "EX New"),
        (GROUP, None),
    ]
    assert client.get(PATH, params={"match": "channel:nfm:451000400"}).json()["suggestions"] == []
    history = client.get("/api/v1/changes").json()["changes"]
    assert history[0]["edit"]["kind"] == "name" and history[0]["id"] == reply.json()["id"]
    undo = "/api/v1/changes/" + reply.json()["id"] + "/undo"
    assert client.post(undo, json={}).json()["counts"]["undone"] == 1
    assert not world.edits()
    assert client.get(PATH).json()["suggestions"] == queue
    group = client.get(PATH, params={"subject": GROUP}).json()["suggestions"][0]
    assert client.post(
        PATH + "/" + group["candidates"][0]["id"], json={"action": "accept"}
    ).is_success
    assert world.edits() == [("name", GROUP, "EX Lamps", None)]


def details(client, subject):
    return client.get(PATH, params={"subject": subject}).json()["suggestions"][0]["candidates"]


def test_refusal_follows_evidence_and_survives_restore(world: World) -> None:
    rows = targets()
    assert import_file(world, rows) == cli.OK
    client = world.browser()
    first, second = details(client, CHANNEL)
    action = PATH + "/" + first["id"]
    assert client.post(action, json={"action": "refuse"}).json() == {"refused": True}
    assert client.post(action, json={"action": "accept"}).status_code == 409
    assert details(client, CHANNEL) == [second]
    assert not world.edits()
    assert (
        cli.main(["viewer", "backup", str(world.folder), "--config", str(world.config)]) == cli.OK
    )
    world.pg.execute("DROP SCHEMA viewer CASCADE")
    backup = next(world.folder.glob("viewer-*.zip"))
    assert cli.main(["viewer", "restore", str(backup), "--config", str(world.config)]) == cli.OK
    assert details(client, CHANNEL) == [second]
    updated = rows[1]["candidates"][0]
    updated.update(version="2", name="EX LANTERN", source="Edited notes")
    updated["for"] = ["Same  channel", "same shift"]
    rows[1]["uses"] = 33
    assert import_file(world, [rows[1]]) == cli.OK
    assert [c["name"] for c in details(client, CHANNEL)] == ["EX Wick"]
    assert client.post(PATH + "/" + second["id"], json={"action": "accept"}).status_code == 409
    assert details(client, GROUP)[0]["name"] == "EX Lamps"
    updated["against"].append("Different shift today")
    assert import_file(world, [rows[1]]) == cli.OK
    assert [c["name"] for c in details(client, CHANNEL)] == ["EX LANTERN", "EX Wick"]


def test_import_generated_rankings_preserves_refusal(world: World) -> None:
    def load(updated: bool = False) -> None:
        path = proposals(world.folder, updated=updated)
        assert (
            cli.main(["viewer", "import-suggestions", str(path), "--config", str(world.config)])
            == cli.OK
        )

    load()
    client = world.browser()
    clear, tied, missing = (f"channel:dmr:{hz}" for hz in (CLEAR, TIED, MISSING))
    queue = {row["subject"]: row for row in client.get(PATH).json()["suggestions"]}
    assert queue[clear]["possible"] == FIRST
    assert queue[tied]["possible"] is None and missing not in queue
    tied_choice = details(client, tied)[0]["id"]
    assert (
        client.post(
            PATH + "/" + tied_choice, json={"action": "accept", "value": "EX Label"}
        ).status_code
        == 400
    )
    first, alternate = details(client, clear)
    assert client.post(PATH + "/" + first["id"], json={"action": "refuse"}).json() == {
        "refused": True
    }
    load(updated=True)
    (review,) = client.get(PATH, params={"subject": clear}).json()["suggestions"]
    assert review["possible"] is None and review["uses"] == 12
    (still_open,) = review["candidates"]
    assert still_open["context_only"] and still_open["for"] == alternate["for"]
    assert not world.edits()


def test_masked_and_stale_choices_cannot_name_things(world: World) -> None:
    rows = targets()
    rows[1]["candidates"] = [candidate(None), candidate("Example type") | {"context_only": True}]
    assert import_file(world, rows) == cli.OK
    client = world.browser()
    masked, context = details(client, CHANNEL)
    assert masked["name"] is None and masked["context_only"]
    for proposal in (masked, context):
        for body in ({"action": "accept"}, {"action": "accept", "value": "EX Label"}):
            assert client.post(PATH + "/" + proposal["id"], json=body).status_code == 400
    radio = PATH + "/" + details(client, RADIO)[0]["id"]
    for value in (" ", None, "x" * 121):
        assert client.post(radio, json={"action": "accept", "value": value}).status_code == 400
    assert not world.edits()
    change(world.browser(), "name", "EX Chosen", subject=RADIO)
    assert client.post(radio, json={"action": "accept"}).status_code == 409
    assert world.edits() == [("name", RADIO, "EX Chosen", None)]


def test_private_versioned_input_is_atomic(world: World, capsys) -> None:
    rows = targets()
    assert import_file(world, rows, mode=0o644) == cli.FAILED
    assert "chmod 600" in capsys.readouterr().err
    assert import_file(world, rows, version=2) == cli.FAILED
    assert import_file(world, [rows[0], rows[0]]) == cli.FAILED
    for bad in (
        {"identity": "EX"},
        {"uses": True},
        {"candidates": [candidate() | {"against": []}]},
        {"candidates": [candidate() | {"source": "EX\x00hidden"}]},
        {"tunings": [{}]},
    ):
        assert import_file(world, [rows[0], rows[1] | bad]) == cli.FAILED
        assert "EX" not in capsys.readouterr().err
    assert world.browser().get(PATH).json()["suggestions"] == []
