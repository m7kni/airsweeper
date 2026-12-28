"""Publish an invented survey through the collection writer and catalogue command."""

from contextlib import closing

import pytest

from airsweeper import cli, config
from airsweeper.storage import Folder
from airsweeper.viewer.import_catalogue import main
from airsweeper.viewer.settings import resolve
from airsweeper.web import collection, finds
from tests.test_program import data, finish
from tests.viewer.test_edits import World, world

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["data", "world"]

GUIDE = "/api/v1/catalogue"


def test_publish_collection(world: World, data: Folder) -> None:
    finish(data)
    folder = world.folder / "private"
    path = folder / collection.DB
    with closing(collection.connect(folder)) as db, db:
        finds.collect(db, data.catalogue, None, None, None)
        slug, key = db.execute(
            "SELECT slug,id FROM sightings ORDER BY abs(hz-433200000) LIMIT 1"
        ).fetchone()
        collection.edit(db, "rename", slug, "Test tone")
        collection.edit(db, "note", slug, "Steady")
        collection.edit(db, "pin", slug, key)
        originals = dict(
            db.execute(
                "SELECT role,data FROM media WHERE example=? AND role IN ('iq','iqmeta')", (key,)
            )
        )
    examples = world.folder / "examples"
    examples.mkdir()
    with world.config.open("a") as out:
        out.write("[viewer.roots.examples]\nprefix='publication/'\nfolder='examples'\n")
    world.settings = resolve(config.load(world.config).viewer, world.folder)
    args = [str(path), "--config", str(world.config), "--source", "Evening"]
    before = collection.checksum(path)
    assert cli.main(["viewer", "import-catalogue", *args]) == 0
    assert collection.checksum(path) == before
    client = world.browser()
    entries = client.get(GUIDE).json()["entries"]
    saved = next(row for row in entries if row.get("slug") == slug)
    assert saved["name"] == "Test tone" and saved["description"] == "Steady"
    assert saved["source"] == "Evening" and saved["bands"] == ["UHF"]
    assert saved["count"] >= 1 and saved["audio"]
    url = f"{GUIDE}/{saved['id']}"
    detail = client.get(url).json()
    assert detail["measurements"]["Width"].endswith(" Hz") and detail["methods"]
    example = detail["examples"][0]
    assert example["pinned"] and abs(example["hz"] - 433_200_000) < 2000
    files = example["files"]
    iq = client.get(f"{GUIDE}/files/{files['iq']}")
    metadata = f"{GUIDE}/files/{files['iqmeta']}"
    meta = client.get(metadata)
    ranged = client.get(metadata, headers={"Range": "bytes=0-"})
    assert iq.status_code == 200 and iq.content == originals["iq"]
    assert meta.status_code == 200 and meta.content == originals["iqmeta"]
    assert ranged.status_code == 206 and ranged.content == meta.content
    assert ranged.headers["content-type"] == "application/json"
    assert meta.headers["content-type"] == "application/json"
    assert meta.json()["captures"][0]["core:frequency"] == example["hz"]
    assert (
        iq.headers["content-disposition"].replace("sigmf-data", "sigmf-meta")
        == meta.headers["content-disposition"]
    )
    assert "publication/" not in client.get(GUIDE + "?export=1").text

    # The owner's edits and matches use the original entry and example positions.
    assert client.post(url, json=detail["personal"] | {"favourite": True}).is_success
    with closing(collection.connect(folder)) as db, db:
        db.execute("INSERT OR REPLACE INTO withheld VALUES(?,0,1)", (key,))
        collection.example(db, slug, "hidden", 99, {}, {}, pinned=True)
        db.execute("INSERT INTO withheld VALUES('hidden',1,0)")
    with pytest.raises(SystemExit) as duplicate:
        main(args)
    assert duplicate.value.code == 1
    assert main([*args[:-1], "Morning"]) == 0
    old = client.get(url).json()
    assert old["personal"]["favourite"] and old["examples"] == detail["examples"]
    exported = client.get(GUIDE + "?export=1").json()["entries"]
    newer = next(r for r in exported if r.get("slug") == slug and r["source"] == "Morning")
    assert len(newer["examples"]) == len(detail["examples"])
    assert "audio" not in newer["examples"][0]["files"]
    assert "iq" in newer["examples"][0]["files"]

    # A damaged file must leave neither a partial catalogue nor orphaned copies.
    published = set(examples.iterdir())
    with closing(collection.connect(folder)) as db, db:
        db.execute("UPDATE media SET digest='damaged' WHERE example=? AND role='thumb'", (key,))
    with pytest.raises(SystemExit) as damaged:
        main([*args[:-1], "Broken"])
    assert damaged.value.code == 1
    assert set(examples.iterdir()) == published
    assert not any(r.get("source") == "Broken" for r in client.get(GUIDE).json()["entries"])
