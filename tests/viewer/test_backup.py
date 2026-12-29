"""Copy the edits to a file and into an empty database. All rows are invented."""

from __future__ import annotations

import json
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from airsweeper import cli
from tests.viewer.data import servers
from tests.viewer.test_edits import NAME, World, change, nine, world
from tests.viewer.test_jobs import begin
from tests.viewer.test_search import made_world

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def run(world: World, *args: object) -> int:
    return cli.main(["viewer", *map(str, args), "--config", str(world.config)])


@pytest.fixture
def destination(world: World) -> Iterator[World]:
    """An independent database, without even the edit schema before the restore."""
    folder = world.folder / "destination"
    folder.mkdir(mode=0o700)
    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
        fresh = made_world(folder, pg, dsn)
        pg.execute("DROP SCHEMA viewer CASCADE")
        try:
            yield fresh
        finally:
            for client in fresh.clients:
                client.__exit__(None, None, None)


def test_restore_into_an_empty_database(
    world: World, destination: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    keys = nine(world)
    client = world.browser()
    batch = change(client, "tag", True, *keys, tag="wrong")
    change(client, "tag", True, keys[4], tag="keep")
    change(client, "note", "tab\there\nand a \\ and é", keys[0])
    change(client, "correction", {"a": [1, None, "x"]}, keys[1], subject="fields")
    change(client, "correction", "later", keys[2], subject="fields")
    change(client, "name", "Example meter", subject=NAME)
    client.post(f"/api/v1/changes/{batch['id']}/undo", json={})
    unfinished = begin(world, client, "e.freq_hz=100000")
    edits, history = world.edits(), client.get("/api/v1/changes").json()
    details = [client.get(f"/api/v1/changes/{c['id']}").json() for c in history["changes"]]
    assert len(edits) == 5 and len(details) == 7
    tags = client.get("/api/v1/edits/tags").json()["tags"]
    names = client.get("/api/v1/edits/names").json()["names"]
    assert [(tag["name"], tag["items"]) for tag in tags] == [("keep", 1), ("wrong", 0)]
    assert [(who["id"], who["name"]) for who in names] == [(NAME, "Example meter")]

    world.pg.execute("""INSERT INTO viewer.idempotency(key,fingerprint,status,reply)
        VALUES('temporary','example',200,'cached')""")
    folder = tmp_path / "backups"
    folder.mkdir()
    capsys.readouterr()
    assert run(world, "backup", folder) == cli.OK
    [path] = folder.iterdir()
    assert capsys.readouterr().out == f"wrote {path}\n"
    assert path.stat().st_mode & 0o777 == 0o600
    with zipfile.ZipFile(path) as bundle:
        about = json.loads(bundle.read("backup.json"))
        archived = {name.removesuffix(".copy") for name in bundle.namelist()} - {"backup.json"}
    tables = world.pg.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname='viewer' AND tablename<>'migration'"
    )
    durable = {name for (name,) in tables} - {"idempotency"}
    assert archived == durable == {table["name"] for table in about["tables"]}

    # It never writes over edits.
    assert run(world, "restore", path) == cli.FAILED
    assert "already has edits" in capsys.readouterr().err
    assert world.edits() == edits

    assert run(destination, "restore", path) == cli.OK
    assert destination.pg.execute("TABLE viewer.idempotency").fetchall() == []
    assert nine(destination) == keys
    assert destination.edits() == edits
    client = destination.browser()
    assert client.get("/api/v1/edits/tags").json()["tags"] == tags
    assert client.get("/api/v1/edits/names").json()["names"] == names
    assert client.get("/api/v1/changes").json() == history
    assert [client.get(f"/api/v1/changes/{c['id']}").json() for c in history["changes"]] == details
    job = client.get(f"/api/v1/jobs/{unfinished['job']}").json()
    assert job["state"] == "failed" and job["error"]

    # Work goes on after it: new numbers do not meet old ones, and redo still knows what to do.
    assert change(client, "tag", True, keys[8], tag="new")["summary"] == "1 of 1 changed"
    assert client.post(f"/api/v1/changes/{batch['id']}/redo", json={}).status_code == 200
    assert destination.tagged("wrong") == [f"invented {n}" for n in range(9)]
    assert world.edits() == edits


def test_restored_edit_words(world: World, destination: World, tmp_path: Path) -> None:
    keys = nine(world)
    change(world.browser(), "correction", {"canopy": ["parasol", None]}, keys[0], subject="fields")
    change(world.browser(), "tag", True, keys[1], tag="lantern")
    assert run(world, "backup", tmp_path) == cli.OK
    [path] = tmp_path.glob("*.zip")
    assert run(destination, "restore", path) == cli.OK
    assert nine(destination) == keys
    change(destination.browser(), "note", "compass", keys[2])

    def hits(word: str) -> list[str]:
        return [
            kind
            for (kind,) in destination.pg.execute(
                "SELECT kind FROM viewer.edit WHERE search_text ### %s", (word,)
            )
        ]

    assert hits("parasol") == ["correction"]
    assert hits("canopy") == []  # JSON keys are not words in the correction.
    assert hits("compass") == ["note"]
    assert destination.pg.execute(
        "SELECT name FROM viewer.tag WHERE name ### 'lantern'"
    ).fetchall() == [("lantern",)]


def test_restore_before_the_loader(world: World, destination: World, tmp_path: Path) -> None:
    change(world.browser(), "note", "saved", nine(world)[0])
    assert run(world, "backup", tmp_path) == cli.OK
    [path] = tmp_path.glob("*.zip")
    destination.pg.execute("DROP SCHEMA viewer_derived, radio CASCADE")
    assert run(destination, "restore", path) == cli.OK
    with servers.connect(destination.settings.read_dsn) as reader:
        assert reader.execute("SELECT value FROM viewer.edit").fetchall() == [("saved",)]
        assert reader.execute("TABLE viewer_derived.loaded").fetchall() == []
        assert reader.execute("SELECT to_regnamespace('radio')").fetchone() == (None,)


def test_restore_rolls_back_on_newer_target(
    world: World, destination: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    change(world.browser(), "note", "saved", nine(world)[0])
    assert run(world, "backup", tmp_path) == cli.OK
    [path] = tmp_path.glob("*.zip")
    destination.pg.execute("""INSERT INTO viewer_derived.migration(name,checksum)
        VALUES('9999_future',repeat('a',64))""")
    assert run(destination, "restore", path) == cli.FAILED
    assert "missing migration for viewer_derived" in capsys.readouterr().err
    assert destination.pg.execute("SELECT to_regnamespace('viewer')").fetchone() == (None,)


def test_a_bad_file_restores_nothing(
    world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    change(world.browser(), "note", "a", nine(world)[0])
    folder = tmp_path / "backups"
    folder.mkdir()
    assert run(world, "backup", folder) == cli.OK
    [path] = folder.iterdir()
    short, newer, text = (tmp_path / name for name in ("short.zip", "newer.zip", "text.zip"))
    text.write_text("not a backup")
    for target in (short, newer):
        with zipfile.ZipFile(path) as old, zipfile.ZipFile(target, "w") as new:
            for name in old.namelist():
                data = old.read(name)
                if target == short and name == "edit.copy":
                    data = b""
                if target == newer and name == "backup.json":
                    data = json.dumps(json.loads(data) | {"migrations": ["9999_later"]}).encode()
                new.writestr(name, data)
    world.pg.execute("DROP SCHEMA viewer CASCADE")
    for target, says in ((short, "damaged"), (newer, "newer version"), (text, "not a backup")):
        capsys.readouterr()
        assert run(world, "restore", target) == cli.FAILED
        assert says in capsys.readouterr().err
        assert world.pg.execute("SELECT to_regnamespace('viewer')").fetchone() == (None,)
    assert run(world, "backup") == cli.USAGE
    assert run(world, "backup", tmp_path / "missing") == cli.FAILED
