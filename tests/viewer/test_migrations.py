"""Migration and readiness through separate loader, editor and reader roles."""

from __future__ import annotations

import hashlib
import shutil

import pytest

from airsweeper import cli, listen_search
from airsweeper.viewer import migrate
from tests.viewer.test_edits import World, world

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def test_missing_migration_blocks_readiness(world: World) -> None:
    client = world.browser()
    assert client.get("/readyz").status_code == 200
    world.pg.execute("DELETE FROM viewer_derived.migration WHERE name='0006_summaries'")
    reply = client.get("/readyz")
    assert reply.status_code == 503
    assert reply.json()["error"]["code"] == "wrong_schema"


def test_later_release(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = shutil.copytree(migrate._FOLDER, world.folder / "sql")
    monkeypatch.setattr(migrate, "_FOLDER", folder)
    client = world.browser()
    upgrade = folder / "edit" / "9999_example.sql"
    statement = b"CREATE TABLE example(word text); INSERT INTO example(word) VALUES ('kept');"
    upgrade.write_bytes(statement)
    assert client.get("/readyz").status_code == 503
    args = ["viewer", "migrate", "--config", str(world.config)]
    assert cli.main(args) == cli.OK
    assert cli.main(args) == cli.OK
    assert world.pg.execute("SELECT word FROM viewer.example").fetchall() == [("kept",)]
    assert world.pg.execute(
        "SELECT checksum FROM viewer.migration WHERE name='9999_example'"
    ).fetchone() == (hashlib.sha256(statement).hexdigest(),)
    assert client.get("/readyz").status_code == 200

    upgrade.write_bytes(statement + b"\n")
    assert client.get("/readyz").status_code == 503
    assert cli.main(args) == cli.FAILED
    upgrade.unlink()
    assert cli.main(args) == cli.FAILED
    assert client.get("/readyz").status_code == 503
    assert world.pg.execute("SELECT word FROM viewer.example").fetchall() == [("kept",)]


def test_refuse_untracked_radio(postgres) -> None:
    pg, _ = postgres
    pg.execute(
        "CREATE TABLE radio.search_version(version int); INSERT INTO radio.search_version(version) VALUES (1)"
    )
    with pytest.raises(ValueError, match="radio"):
        listen_search.initialise(pg)
    assert pg.execute(
        "SELECT to_regclass('radio.event'),to_regclass('radio.migration')"
    ).fetchone() == (None, None)


def test_radio_drift(world: World) -> None:
    world.pg.execute("UPDATE radio.migration SET checksum=repeat('0',64)")
    with pytest.raises(ValueError, match="checksum"):
        listen_search.initialise(world.pg)
    assert world.browser().get("/readyz").status_code == 503
