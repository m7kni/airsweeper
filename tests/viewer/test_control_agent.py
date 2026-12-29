"""Radio registration, assignment and acknowledgement through the real viewer."""

import pytest
from psycopg.errors import InsufficientPrivilege

from airsweeper import listen_search
from airsweeper.control_agent import SyntheticAgent
from tests.viewer.test_edits import World, world

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]
PATH = "/api/v1/operations/radios"


def provision(world: World) -> None:
    pg = world.pg
    pg.execute("CREATE SCHEMA control")
    listen_search.initialise(pg)
    pg.execute("""GRANT USAGE ON SCHEMA control TO example_read, example_edit;
        GRANT SELECT ON control.migration,control.agent TO example_read;
        GRANT SELECT ON control.agent TO example_edit;
        GRANT UPDATE(mode,revision) ON control.agent TO example_edit""")


def test_retune(world: World) -> None:
    provision(world)
    pg = world.pg
    agent = SyntheticAgent(pg, 1)
    try:
        client = world.browser()
        before = agent.step(pg)
        away = agent.step(pg)
        assert before.config.centre_hz != away.config.centre_hz
        [radio] = client.get(PATH).json()["radios"]
        assert radio["current"] and radio["rates"] == [48_000] and radio["health"] == "online"
        change = {
            "slot": 1,
            "generation": radio["generation"],
            "revision": radio["revision"],
            "mode": "pinned",
        }
        assert client.post(PATH, json=change | {"mode": "invalid"}).status_code == 400
        assert client.post(PATH, json=change).status_code == 200
        assert client.post(PATH, json=change).status_code == 409
        assert not client.get(PATH).json()["radios"][0]["current"]
        pinned = agent.step(pg)
        assert pinned.first == 96_000 and pinned.config.centre_hz == 100_000_000
        assert agent.step(pg).config == pinned.config
        [radio] = client.get(PATH).json()["radios"]
        assert radio["current"] and radio["mode"] == "pinned"
        resume = change | {"mode": "roving", "revision": radio["revision"]}
        assert client.post(PATH, json=resume).status_code == 200
        assert agent.step(pg).config == away.config
        replacement = SyntheticAgent(pg, 1)
        replacement.session.stop()
        with pytest.raises(ValueError, match="another session"):
            agent.step(pg)
        assert client.post(PATH, json=change | {"revision": 3}).status_code == 409
        pg.execute("UPDATE control.agent SET received=now()-interval '1 minute'")
        assert client.get(PATH).json()["radios"][0]["health"] == "offline"
        assert client.post(PATH, json=change | {"revision": 3, "generation": 2}).status_code == 409
    finally:
        agent.session.stop()


def test_roles(world: World) -> None:
    assert world.browser().get(PATH).json()["radios"] == []
    provision(world)
    for role, column in [("example_read", "mode"), ("example_edit", "generation")]:
        with pytest.raises(InsufficientPrivilege), world.pg.transaction():
            world.pg.execute(f"SET LOCAL ROLE {role}")
            world.pg.execute(f"UPDATE control.agent SET {column}={column}")
