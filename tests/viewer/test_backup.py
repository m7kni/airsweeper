"""Copy the edits to a file and into an empty database. All rows are invented."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from airsweeper import cli
from tests.viewer.test_edits import NAME, World, change, nine, world
from tests.viewer.test_jobs import begin

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def run(world: World, *args: object) -> int:
    return cli.main(["viewer", *map(str, args), "--config", str(world.config)])


def test_restore_into_an_empty_database(
    world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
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

    folder = tmp_path / "backups"
    folder.mkdir()
    capsys.readouterr()
    assert run(world, "backup", folder) == cli.OK
    [path] = folder.iterdir()
    assert capsys.readouterr().out == f"wrote {path}\n"
    assert path.stat().st_mode & 0o777 == 0o600
    with zipfile.ZipFile(path) as bundle:
        about = json.loads(bundle.read("backup.json"))
        names = {name.removesuffix(".copy") for name in bundle.namelist()} - {"backup.json"}
    tables = world.pg.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname='viewer' AND tablename<>'migration'"
    )
    assert names == {name for (name,) in tables} == {table["name"] for table in about["tables"]}

    # It never writes over edits.
    assert run(world, "restore", path) == cli.FAILED
    assert "already has edits" in capsys.readouterr().err
    assert world.edits() == edits

    # An empty database: no edits, and the search copy loaded afresh.
    world.pg.execute("DROP SCHEMA viewer CASCADE; DROP SCHEMA radio CASCADE; CREATE SCHEMA radio")
    world.build()
    assert run(world, "restore", path) == cli.OK
    nine(world)
    assert world.edits() == edits
    assert client.get("/api/v1/changes").json() == history
    assert [client.get(f"/api/v1/changes/{c['id']}").json() for c in history["changes"]] == details
    job = client.get(f"/api/v1/jobs/{unfinished['job']}").json()
    assert job["state"] == "failed" and job["error"]

    # Work goes on after it: new numbers do not meet old ones, and redo still knows what to do.
    assert change(client, "tag", True, keys[8], tag="new")["summary"] == "1 of 1 changed"
    assert client.post(f"/api/v1/changes/{batch['id']}/redo", json={}).status_code == 200
    assert world.tagged("wrong") == [f"invented {n}" for n in range(9)]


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
