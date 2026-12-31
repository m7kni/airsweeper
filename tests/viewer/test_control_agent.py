"""Radio registration, assignment and acknowledgement through the real viewer."""

import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from psycopg.errors import InsufficientPrivilege

from airsweeper import cli, listen_search
from airsweeper.control_agent import SyntheticAgent
from airsweeper.sources import airspy
from tests.test_agent_drivers import Callback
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


@pytest.mark.parametrize(
    ("settings", "flags", "reason"),
    [
        ('driver="airspy"\nrate_hz=2500000\nbias_t=true', [], "antenna power off"),
        ('driver="airspy"', [], "rate_hz"),
        ('driver="soapy"\nrate_hz=2500000', [], "requires an Airspy"),
        ('driver="airspy"\nrate_hz=2500000', ["--spool", "unused"], "forbids --spool"),
    ],
)
def test_unsafe_config_rejected_before_connecting(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], settings: str, flags: list[str], reason: str
) -> None:
    (tmp_path / "config.toml").write_text(f'[[radio]]\nlabel="bench"\n{settings}\n')
    args = [
        "agent",
        "--data",
        str(tmp_path),
        "--configured",
        "--radio",
        "bench",
        "--control-dsn-file",
        str(tmp_path / "absent"),
        "--slot",
        "4",
    ]
    assert cli.main([*args, *flags]) != 0
    assert reason in capsys.readouterr().err


def test_configured_assignments(
    world: World, postgres, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the native library is invented. Drive the agent from the viewer API."""
    provision(world)
    client = world.browser()
    _, dsn = postgres
    library = Callback()
    monkeypatch.setattr(airspy, "_library", lambda: library)
    monkeypatch.setattr(airspy, "serials", lambda: ["invented"])
    monkeypatch.setenv("AIRSWEEPER_LOCKS", str(tmp_path / "locks"))
    settings = tmp_path / "config.toml"
    radio = '[[radio]]\nlabel="bench"\ndriver="airspy"\nrate_hz=2500000\n'
    args = [
        "agent",
        "--data",
        str(tmp_path),
        "--configured",
        "--radio",
        "bench",
        "--control-dsn-file",
        str(dsn),
        "--slot",
        "4",
        "--centre-hz",
        "101000000",
    ]
    # An authorised pin is not enough if the sweep would leave the local range.
    settings.write_text(radio + "high_hz=101050000\n")
    assert cli.main(args) != 0
    assert ("airspy_start_rx", 0) not in library.calls
    assert client.get(PATH).json()["radios"] == []
    assert library.calls[-1][0] == "airspy_close"
    library.calls.clear()
    settings.write_text(radio)
    samples = np.zeros(260_000, dtype=np.int16)

    def operate() -> None:
        for mode, away in [("roving", True), ("pinned", False), ("roving", True)]:
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                if ("airspy_start_rx", 0) in library.calls:
                    library.send(samples)
                rows = client.get(PATH).json()["radios"]
                if rows and rows[0]["current"] and rows[0]["mode"] == mode:
                    row = rows[0]
                    if (row["centre_hz"] != 101_000_000) == away:
                        break
                time.sleep(0.03)
            else:
                pytest.fail(f"no confirmed {mode} tuning")
            assert row["rates"] == [2_500_000] and row["usable"] == 0.8
            assert row["centre_hz"] in (101_000_000, 101_048_000, 101_096_000)
            assert ("airspy_set_freq", row["centre_hz"]) in library.calls
            change = {key: row[key] for key in ("slot", "generation", "revision")}
            target = "pinned" if away else "roving"
            assert client.post(PATH, json=change | {"mode": target}).status_code == 200
        # Lose the input before the next acknowledgement.
        library.send(samples, lost=1)

    with ThreadPoolExecutor(1) as workers:
        edits = workers.submit(operate)
        status = cli.main(args)
        edits.result(timeout=25)
        assert status != 0
    assert not client.get(PATH).json()["radios"][0]["current"]
    assert library.calls.count(("airspy_start_rx", 0)) == 1
    assert [value for name, value in library.calls if name == "airspy_set_rf_bias"] == [0]
    assert ("airspy_stop_rx", 0) in library.calls
    assert library.calls[-1][0] == "airspy_close"


@pytest.mark.parametrize("event", ["INSERT", "UPDATE"])
def test_stalled_control_releases_receiver(
    world: World, postgres, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    """Stall registration or the first acknowledgement on an established connection."""
    provision(world)
    _, dsn = postgres
    world.pg.execute(f"""CREATE SEQUENCE control.entered;
        CREATE FUNCTION control.stall() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM nextval('control.entered');
            PERFORM pg_sleep(8);
            RAISE EXCEPTION 'end of simulated stall';
        END $$;
        CREATE TRIGGER stall BEFORE {event} ON control.agent
        FOR EACH ROW EXECUTE FUNCTION control.stall()""")

    class OneBlock(Callback):
        def airspy_start_rx(self, device: Any, callback: Any, context: Any) -> int:
            result = super().airspy_start_rx(device, callback, context)
            self.send(np.zeros(260_000, dtype=np.int16))
            return result

    library = OneBlock()
    monkeypatch.setattr(airspy, "_library", lambda: library)
    monkeypatch.setattr(airspy, "serials", lambda: ["invented"])
    monkeypatch.setenv("AIRSWEEPER_LOCKS", str(tmp_path / "locks"))
    (tmp_path / "config.toml").write_text(
        '[[radio]]\nlabel="bench"\ndriver="airspy"\nrate_hz=2500000\n'
    )
    args = [
        "agent",
        "--data",
        str(tmp_path),
        "--configured",
        "--radio",
        "bench",
        "--control-dsn-file",
        str(dsn),
        "--slot",
        "4",
    ]
    started = time.monotonic()
    assert cli.main(args) != 0
    elapsed = time.monotonic() - started
    assert world.pg.execute("SELECT is_called FROM control.entered").fetchone() == (True,)
    assert ("airspy_stop_rx", 0) in library.calls
    assert library.calls[-1][0] == "airspy_close"
    assert elapsed < 7, "receiver held until stalled database replied"


def test_roles(world: World) -> None:
    assert world.browser().get(PATH).json()["radios"] == []
    provision(world)
    for role, column in [("example_read", "mode"), ("example_edit", "generation")]:
        with pytest.raises(InsufficientPrivilege), world.pg.transaction():
            world.pg.execute(f"SET LOCAL ROLE {role}")
            world.pg.execute(f"UPDATE control.agent SET {column}={column}")
