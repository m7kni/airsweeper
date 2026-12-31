"""Read harvest load status after the real loader processes invented accepted results."""

from datetime import UTC, datetime
from pathlib import Path

from jsonschema import Draft202012Validator

from airsweeper import listen_store
from airsweeper.harvest import bundles, replica, store
from tests.viewer.data import Recording
from tests.viewer.test_edits import World, world
from tests.viewer.test_recordings import PLAN, Night

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]

URL = "/api/v1/harvest/status"


def sealed(results: Path, number: int, minutes: int) -> str:
    folder = results / PLAN / str(number) / "1"
    folder.mkdir(mode=0o700, parents=True)
    rec = Recording(
        f"load-{number}", "EX-Radio", datetime(2025, 1, 1, number, tzinfo=UTC), 150_000_000, minutes
    )
    rec.add("calls", "nfm", 10, seconds=2, status="no audio")
    with listen_store.run(folder / "harvest.db", {}) as (db, run):
        listen_store.insert(db, run, folder, rec.rows, rec.source)
        db.executescript(store.SCHEMA + store.FORMAT)
    bundles.seal(folder)
    return bundles.sha(folder / "manifest.json")


def test_status_tracks_successful_harvest_loads(world: World) -> None:
    night = Night(world)
    client = night.client
    document = client.get("/api/v1/openapi.json").json()
    reply = document["paths"][URL]["get"]["responses"]["200"]
    validate = Draft202012Validator(document).evolve(
        schema=reply["content"]["application/json"]["schema"]
    )

    def read():
        response = client.get(URL)
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "private, no-store"
        body = response.json()
        validate.validate(body)
        return body["status"]

    def mark() -> datetime:
        [(loaded,)] = world.pg.execute("SELECT max(loaded) FROM radio.harvest_job")
        return loaded

    assert read() == {"last_loaded": None, "loaded": 0, "waiting": 0, "hours": 0}
    results = world.folder / "results"
    for number, minutes in ((1, 30), (2, 45)):
        night.job(
            number,
            loaded=None,
            seconds=minutes * 60,
            digest=sealed(results, number, minutes),
            artifact=1,
        )
    night.job(3, "ready", seconds=7200)
    night.job(4, "running", seconds=7200)
    night.job(5, "error", seconds=7200, error="ValueError")
    assert read() == {"last_loaded": None, "loaded": 0, "waiting": 2, "hours": 0}

    replica.consume(world.pg, {"results": results}, PLAN, None, True, ordinal=1)
    first = read()
    assert (first["loaded"], first["waiting"], first["hours"]) == (1, 1, 0.5)
    assert datetime.fromisoformat(first["last_loaded"]) == mark()

    # A failed first load remains waiting and cannot advance the last load or hours.
    replica.consume(world.pg, {"results": world.folder / "missing"}, PLAN, None, True, ordinal=2)
    [(failure,)] = world.pg.execute("SELECT load_error FROM radio.harvest_job WHERE ordinal=2")
    assert failure == "FileNotFoundError"
    assert read() == first

    replica.consume(world.pg, {"results": results}, PLAN, None, True, ordinal=2)
    second = read()
    assert (second["loaded"], second["waiting"], second["hours"]) == (2, 0, 1.25)
    assert datetime.fromisoformat(second["last_loaded"]) == mark()
    assert second["last_loaded"] > first["last_loaded"]

    # A failed top-up leaves the earlier successful result readable.
    world.pg.execute("UPDATE radio.harvest_job SET load_error='OSError' WHERE ordinal=2")
    assert read() == second
    assert client.get("/api/v1/harvest").json() == {"published": 1, "waiting": 1}
    world.pg.execute("REVOKE SELECT ON radio.harvest_job FROM example_read")
    assert read() is None
