"""A successful top-up is visible to the viewer without counting a new recording."""

from datetime import datetime

from airsweeper.harvest import replica
from tests.viewer.test_edits import World, world
from tests.viewer.test_harvest_load_status import URL, sealed
from tests.viewer.test_recordings import PLAN, Night

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def test_successful_topup_advances_load_status(world: World) -> None:
    night = Night(world)
    results = world.folder / "results"
    night.job(1, loaded=None, seconds=1800, digest=sealed(results, 1, 30), artifact=1)

    def status():
        response = night.client.get(URL)
        assert response.status_code == 200, response.text
        return response.json()["status"]

    def load() -> None:
        replica.consume(world.pg, {"results": results}, PLAN, None, True, ordinal=1)

    load()
    first = status()
    [(original,)] = world.pg.execute("SELECT loaded FROM radio.harvest_job")
    assert original is not None
    assert (first["loaded"], first["waiting"], first["hours"]) == (1, 0, 0.5)
    [(loader,)] = world.pg.execute("SELECT loader FROM radio.harvest_source")

    # Model a recording last processed by the first loader release.
    world.pg.execute("UPDATE radio.harvest_source SET loader=1")
    assert loader > 1
    load()
    assert world.pg.execute("SELECT loader FROM radio.harvest_source").fetchall() == [(loader,)]
    assert world.pg.execute("SELECT loaded, load_error FROM radio.harvest_job").fetchall() == [
        (original, None)
    ]
    topped_up = status()
    assert (topped_up["loaded"], topped_up["waiting"], topped_up["hours"]) == (1, 0, 0.5)
    assert datetime.fromisoformat(topped_up["last_loaded"]) > datetime.fromisoformat(
        first["last_loaded"]
    ), "successful top-up did not advance the viewer's last_loaded timestamp"
