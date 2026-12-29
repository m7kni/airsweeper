"""Saved evidence survives a missing recording and a second browser's edits."""

import io
import json
import zipfile
from dataclasses import replace
from uuid import uuid4

from psycopg.types.json import Jsonb

from airsweeper.viewer.settings import Root
from tests.viewer.test_edits import World, world
from tests.viewer.test_refresh import catch_up

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]

LIST = "/api/v1/collections"
GUIDE = "/api/v1/catalogue"


def test_order_conflict_export_and_undo(world: World) -> None:
    world.load("first", ("blue", 1), ("green", 2))
    items = [
        {"key": key, "recording": rec.replace("-", ""), "evidence": text, "verified": i == 0}
        for i, (text, key, rec) in enumerate(world.texts())
    ]
    client = world.browser()
    first = {"name": "Garden", "items": items}
    made = client.post(LIST, json=first)
    assert made.status_code == 200, made.text
    path = LIST + "/" + made.json()["id"]
    book = client.get(path).json()
    assert book["items"] == items
    update = {"name": "Garden calls", "items": items[::-1], "revision": book["revision"]}
    saved = client.post(path, json=update)
    assert saved.status_code == 200, saved.text
    assert world.browser().post(path, json=update | {"name": "Too late"}).status_code == 409
    download = client.get(path + "/export")
    assert "attachment" in download.headers["content-disposition"]
    assert download.json()["items"] == items[::-1]
    assert download.json()["name"] == "Garden calls"
    change = saved.json()["change"]["id"]
    assert client.post(f"/api/v1/changes/{change}/undo", json={}).is_success
    assert client.get(path).json()["items"] == items
    world.load("first", ("other", 3), version="2")
    kept = client.get(path).json()
    assert kept["items"] == items
    assert kept["present"] == [False, False]
    assert client.post(
        path, json=update | {"name": "Kept", "revision": kept["revision"]}
    ).is_success


def test_only_full_existing_pairs_and_distinct_members(world: World) -> None:
    world.load("first", ("blue", 1))
    _, key, rec = world.texts()[0]
    item = {"key": key, "recording": rec.replace("-", ""), "evidence": "", "verified": None}
    client = world.browser()
    for items in (
        [item, item],
        [item | {"key": key[:32]}],
        [item | {"recording": uuid4().hex}],
        [item | {"entry": str(uuid4())}],
        [item | {"verified": 1}],
    ):
        assert client.post(LIST, json={"name": "Try", "items": items}).status_code == 400
    assert (
        client.post(
            "/api/v1/changes", json={"kind": "collection", "subject": "x", "value": {}}
        ).status_code
        == 400
    )
    assert client.get(LIST).json()["collections"] == []
    world.settings = replace(world.settings, edit_dsn="")
    reader = world.browser()
    assert not reader.get(LIST).json()["writable"]
    assert reader.post(LIST, json={"name": "Only read", "items": []}).status_code == 403


def test_portable_evidence_and_type_guide(world: World) -> None:
    world.load("example", ("Private decoded text", 1))
    _, key, rec = world.texts()[0]
    client = world.browser()
    note = "One line\n![untrusted](example)"
    items = [
        {"entry": "type:dmr", "verified": None, "evidence": note},
        {
            "key": key,
            "recording": rec.replace("-", ""),
            "verified": False,
            "evidence": "Check later",
        },
    ]
    book = {"name": "Examples", "items": items}
    made = client.post(LIST, json=book)
    assert made.is_success, made.text
    path = LIST + "/" + made.json()["id"]
    assert client.get(path).json()["records"][0]["type"] == "dmr"
    data = client.get(path + "/export?format=md").text
    assert "    ![untrusted](example)" in data and data.index(note.splitlines()[0]) < data.index(
        "Check later"
    )
    with zipfile.ZipFile(io.BytesIO(client.get(path + "/export?format=zip").content)) as bundle:
        assert set(bundle.namelist()) == {"collection.md", "collection.json"}
        assert bundle.read("collection.md").decode() == data
        assert json.loads(bundle.read("collection.json"))["items"] == items
        assert all(b"Private decoded text" not in bundle.read(name) for name in bundle.namelist())
    assert client.get(path + "/export?format=unknown").status_code == 400
    items[0]["entry"] = "type:unknown-example-type"
    assert client.post(LIST, json=book).status_code == 400


def test_type_counts_and_personal_note(world: World) -> None:
    world.load("first", ("blue", 1), ("green", 2))
    catch_up(world)
    client = world.browser()
    reply = client.get(GUIDE)
    assert reply.status_code == 200, reply.text
    found = {r["id"]: r for r in reply.json()["entries"]}
    assert found["type:example"]["count"] == 2
    assert found["type:dmr"]["count"] == 0
    path = GUIDE + "/type:dmr"
    assert client.get(path).json()["measurements"]
    personal = {
        "name": "My radios",
        "note": "Two time slots",
        "favourite": True,
        "links": {},
        "revision": None,
    }
    assert client.post(path, json=personal).is_success
    assert client.post(path, json=personal | {"note": "Old page"}).status_code == 409
    assert client.get(path).json()["personal"]["note"] == "Two time slots"
    assert client.get(path + "/example.png").content.startswith(b"\x89PNG")
    assert client.get(path + "/example.wav").content.startswith(b"RIFF")


def test_two_sources_same_slug_and_an_unmatched_recording(world: World) -> None:
    world.load("example", ("first", 1))
    _, key, rec = world.texts()[0]
    where = {"key": key, "recording": rec.replace("-", "")}
    sound, earlier, later = uuid4(), uuid4(), uuid4()
    folder = world.folder / "gallery"
    folder.mkdir()
    world.settings = replace(world.settings, roots={"examples": Root("gallery", folder)})
    client = world.browser()
    wav = client.get(GUIDE + "/type:dmr/example.wav").content
    (folder / "preview.wav").write_bytes(wav)
    detail = {
        "name": "Night",
        "description": "Pulse train",
        "category": "telemetry",
        "certainty": "measured",
        "bands": ["Upper"],
        "where": "Upper",
        "keywords": "pulse",
        "count": 3,
        "first": "2001-02-03",
        "last": None,
        "strength": 12.5,
        "methods": ["Timing"],
        "measurements": {"Width": "2 kHz"},
        "downloads": {"helper": str(uuid4())},
        "examples": [
            {"files": {"audio": str(sound)}, "caption": "2 s", "pinned": True, "hz": None}
        ],
    }
    for source, entry in [("One", earlier), ("Two", later)]:
        world.pg.execute(
            "INSERT INTO viewer.catalogue_entry(id,source,slug,detail) VALUES(%s,%s,'night',%s)",
            (entry, source, Jsonb(detail)),
        )
    world.pg.execute(
        "INSERT INTO viewer.catalogue_file VALUES(%s,%s,%s,%s)",
        (sound, earlier, "gallery/preview.wav", uuid4()),
    )
    index = client.get(GUIDE).json()["entries"]
    assert {(r["id"], r["unlinked"]) for r in index if r.get("slug") == "night"} == {
        (str(earlier), 1),
        (str(later), 1),
    }
    path = GUIDE + "/" + str(earlier)
    book = {
        "name": "Checks",
        "items": [{"entry": str(earlier), "verified": False, "evidence": "Still uncertain"}],
    }
    made = client.post(LIST, json=book)
    report = LIST + "/" + made.json()["id"] + "/export"
    assert client.get(report).json()["records"][0]["description"] == "Pulse train"
    assert client.get(LIST).json()["collections"][0]["unverified"] == 1
    personal = client.get(path).json()["personal"]
    assert (
        client.post(
            path, json=personal | {"links": {"0": where | {"recording": uuid4().hex}}}
        ).status_code
        == 400
    )
    assert client.post(path, json=personal | {"links": {"0": where}}).is_success
    record = client.get(report).json()["records"][0]
    assert record["personal"]["links"] == {"0": where}
    assert record["examples"] == detail["examples"]
    world.load("example", ("new", 1.1), version="2")
    assert client.get(path).json()["missing"] == ["0"]
    assert client.get(report).json()["records"][0]["missing"] == ["0"]
    index = client.get(GUIDE).json()["entries"]
    assert next(e for e in index if e["id"] == str(earlier))["unlinked"] == 1
    assert "preview.wav" not in client.get(report).text
    file = GUIDE + "/files/" + str(sound)
    part = client.get(file, headers={"Range": "bytes=1-7"})
    assert part.status_code == 206 and part.content == wav[1:8]
    assert client.get(file, headers={"Range": f"bytes={len(wav)}-"}).status_code == 416
    (folder / "escape.wav").symlink_to(folder / "preview.wav")
    for location in ("gallery/../preview.wav", "gallery/escape.wav", "gallery/file.html"):
        world.pg.execute(
            "UPDATE viewer.catalogue_file SET location=%s WHERE id=%s", (location, sound)
        )
        assert client.get(file).status_code == 403
