"""A non-speech test burst goes through the loader and the actual viewer API."""

import sqlite3
import time
from contextlib import closing

import psycopg
import pytest

from airsweeper.config import load
from airsweeper.control_agent import SyntheticAgent
from airsweeper.pinned_spool import Outbox
from airsweeper.viewer.settings import resolve
from tests.viewer.test_control_agent import provision
from tests.viewer.test_edits import World, world

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def test_pinned_call(world: World) -> None:
    provision(world)
    folder = world.folder / "spool"
    world.config.write_text(
        world.config.read_text() + f"\n[viewer.roots.audio]\nprefix='{folder}'\nfolder='{folder}'\n"
    )
    world.settings = resolve(load(world.config).viewer, world.folder)
    spool = Outbox(folder)
    agent = SyntheticAgent(world.pg, 1, spool)
    client = world.browser()
    path = "/api/v1/operations/radios"
    try:
        assert (
            client.post(
                path, json={"slot": 1, "generation": 1, "revision": 1, "mode": "pinned"}
            ).status_code
            == 200
        )
        world.pg.execute("LISTEN airsweeper_pinned")
        start = time.monotonic()
        agent.step(world.pg)
        reply = client.get("/api/v1/search", params={"kind": "call"})
        assert reply.status_code == 200, reply.text
        [hit] = reply.json()["items"]
        audio = client.get(f"/api/v1/items/{hit['key']}/audio")
        assert audio.status_code == 200 and audio.headers["content-type"] == "audio/mpeg", (
            audio.status_code
        )
        assert audio.content == next(folder.glob("*/*.mp3")).read_bytes()
        assert time.monotonic() - start < 10
        assert [n.channel for n in world.pg.notifies(timeout=1, stop_after=1)] == [
            "airsweeper_pinned"
        ]
        with psycopg.connect(world.settings.edit_dsn, autocommit=True) as unavailable:
            pass
        with pytest.raises(psycopg.OperationalError):
            agent.step(unavailable)
        agent.disconnected()
        with closing(sqlite3.connect(folder / "outbox.sqlite")) as db:
            assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
            [(name,)] = db.execute("SELECT name FROM pending").fetchall()
        with pytest.raises(psycopg.OperationalError):
            spool.flush(unavailable)
        recovered = Outbox(folder)
        agent.spool = recovered
        assert (
            client.post(
                path, json={"slot": 1, "generation": 1, "revision": 2, "mode": "roving"}
            ).status_code
            == 200
        )
        agent.step(world.pg)
        assert recovered.flush(world.pg) == 0
        assert world.pg.execute("SELECT count(*) FROM radio.call").fetchone() == (2,)
        # A crash after commit but before removing the outbox entry must not duplicate it.
        with closing(sqlite3.connect(folder / "outbox.sqlite")) as db, db:
            db.execute("INSERT INTO pending(name) VALUES(?)", (name,))
        assert recovered.flush(world.pg) == 1
        assert world.pg.execute("SELECT count(*) FROM radio.call").fetchone() == (2,)
        assert len(list(folder.glob("*/*.sigmf-data"))) == 2
    finally:
        agent.session.stop()
