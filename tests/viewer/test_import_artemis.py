"""Check an offline catalogue using the real importer and the public viewer API."""

import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest

from airsweeper import cli
from airsweeper.viewer.settings import Root
from tests.viewer.data.artemis import snapshot
from tests.viewer.test_edits import World, world

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def test_import_artemis(world: World) -> None:
    examples = world.folder / "examples"
    examples.mkdir()
    root = Root("gallery", examples)
    world.settings = replace(world.settings, roots={"examples": root})
    with world.config.open("a") as config:
        config.write("[viewer.roots.examples]\nprefix='gallery'\nfolder='examples'\n")
    source = snapshot(examples)
    before = {p: p.read_bytes() for p in source.rglob("*") if p.is_file()}
    command = [
        "viewer",
        "import-artemis",
        str(source),
        "--config",
        str(world.config),
        "--source",
        "Test edition",
    ]
    assert cli.main(command) == 0
    assert before == {p: p.read_bytes() for p in examples.rglob("*") if p.is_file()}
    with pytest.raises(SystemExit) as duplicate:
        cli.main(command)
    assert duplicate.value.code == 1
    client = world.browser()
    path = "/api/v1/catalogue"
    index = client.get(path)
    assert "not for the index" not in index.text and str(source) not in index.text
    entries = {r["name"]: r for r in index.json()["entries"] if r.get("source") == "Test edition"}
    assert set(entries) == {"Test pulses", "Test chirps"}
    pulses = entries["Test pulses"]
    assert pulses["artemis"] == {
        "frequency": [150000000, 151000000],
        "bandwidth": [12000],
        "modulation": ["FSK", "PSK"],
        "acf": [2.5],
    }
    item = client.get(f"{path}/{pulses['id']}").json()
    assert not item["writable"] and not pulses["unlinked"] and not pulses["count"]
    assert client.post(f"{path}/{pulses['id']}", json=item["personal"]).status_code == 403
    [example] = item["examples"]
    for role, name in (("long", "2.png"), ("audio", "3.ogg")):
        result = client.get(f"{path}/files/{example['files'][role]}")
        assert result.content == before[source / "media" / name]
    assert not entries["Test chirps"]["audio"]
    with closing(sqlite3.connect(source / "data.sqlite")) as db:
        db.execute("UPDATE signals SET name=NULL WHERE sig_id=8")
        db.commit()
    with pytest.raises(SystemExit) as broken:
        cli.main([*command[:-1], "Broken"])
    assert broken.value.code == 1
    assert not world.pg.execute(
        "SELECT 1 FROM viewer.catalogue_entry WHERE source='Broken'"
    ).fetchone()


def test_indirect_preview_is_refused(world: World) -> None:
    from airsweeper.viewer.import_artemis import import_artemis

    folder = snapshot(world.folder)
    picture = folder / "media" / "2.png"
    picture.rename(folder / "original.png")
    picture.symlink_to(folder / "original.png")
    with pytest.raises(ValueError, match="indirect preview"):
        import_artemis(world.pg, folder, "Invalid edition", Root("gallery", world.folder))
