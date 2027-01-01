"""Exercise the installed service code in a fresh interpreter for each revision."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import psycopg
from starlette.testclient import TestClient

from airsweeper.config import load
from airsweeper.harvest import leases, replica
from airsweeper.listen import transcript_queue
from airsweeper.viewer import migrate
from airsweeper.viewer.app import create_app
from airsweeper.viewer.db import Database
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.settings import Settings, resolve


async def worker_ready(settings: Settings) -> bool:
    db = Database(settings.read_dsn, settings.edit_dsn)
    await db.open()
    try:
        return await db.check_worker()
    except Problem as error:
        assert error.body["error"]["code"] == "wrong_schema"
        return False
    finally:
        await db.close()


def exercise(folder: Path, phase: str) -> None:
    settings = resolve(load(folder / "viewer.toml").viewer, folder)
    with psycopg.connect((folder / "loader.dsn").read_text(), autocommit=True) as pg:
        pg.execute("SET search_path=radio,public")
        if phase == "install":
            pg.execute(leases.SCHEMA, prepare=False)
            replica.initialise(pg)
            pg.execute("""GRANT USAGE ON SCHEMA radio TO example_read,example_edit;
                GRANT SELECT ON ALL TABLES IN SCHEMA radio TO example_read,example_edit;
                GRANT USAGE ON SCHEMA control TO example_read;
                GRANT SELECT ON ALL TABLES IN SCHEMA control TO example_read""")
            migrate.migrate(settings)
        loader_compatible = phase != "incompatible"
        compatible = loader_compatible and phase != "incompatible-viewer"
        headers = {"origin": "http://localhost"}
        with TestClient(create_app(settings), "http://localhost", headers=headers) as client:
            # A fresh editor must not need a readiness poll before its first write.
            reply = client.post(
                "/api/v1/changes",
                json={"kind": "name", "subject": f"sensor::{phase}", "value": phase},
            )
            assert reply.status_code == (200 if compatible else 503), reply.text
            if not compatible:
                assert reply.json()["error"]["code"] == "wrong_schema"
            assert client.get("/readyz").status_code == (200 if compatible else 503)
            assert client.get("/api/v1/unknown").status_code == (200 if compatible else 503)
        assert asyncio.run(worker_ready(settings)) == compatible
        # The speech queue is independent of the harvest queue's last-load mark.
        assert transcript_queue.count(pg) == (0, 0, 0)
        if loader_compatible:
            replica.initialise(pg)
            transcript_queue.register(pg, phase)
            assert pg.execute(
                "SELECT DISTINCT version FROM radio.transcript_model WHERE source='openvino'"
            ).fetchall() == [(phase,)]
        else:
            try:
                replica.initialise(pg)
            except ValueError as error:
                assert "missing migration" in str(error)
            else:
                raise AssertionError("old loader accepted a newer ledger")


if __name__ == "__main__":
    source, directory, action = sys.argv[1:]
    assert Path(migrate.__file__).resolve().is_relative_to(Path(source).resolve())
    exercise(Path(directory), action)
