"""Opening Devices should not re-read the reports the worker has already counted."""

import asyncio
import re
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from starlette.requests import Request

from airsweeper.viewer import refresh
from airsweeper.viewer.api import devices
from tests.viewer.data import devices as reports
from tests.viewer.test_devices import ask
from tests.viewer.test_edits import World, world
from tests.viewer.test_refresh import catch_up, load, remove

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def test_device_list_history_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check the SQL sent on opening the screen even on runners without PostgreSQL."""
    conn = MagicMock()
    cursor = AsyncMock()
    cursor.fetchall.return_value = []
    conn.cursor.return_value = nullcontext(cursor)
    db = SimpleNamespace(read=lambda: nullcontext(conn))
    app = SimpleNamespace(state=SimpleNamespace(db=db))
    monkeypatch.setattr(devices, "_there", AsyncMock())
    monkeypatch.setattr(refresh, "existing", AsyncMock(side_effect=lambda _, *tables: set(tables)))
    monkeypatch.setattr(refresh, "status", AsyncMock(return_value={"loading": False}))
    request = Request({"type": "http", "app": app, "query_string": b""})
    assert asyncio.run(devices.devices(request)).status_code == 200
    cursor.execute.assert_awaited()
    for call in cursor.execute.await_args_list:
        query = call.args[0].decode()
        assert not re.search(r"\b(?:event_party|measurement)\b", query), (
            "opening Devices re-reads individual reports after refresh"
        )


def test_device_list_matches_reports_through_loads(world: World) -> None:
    shifts = reports._rows()
    for shift in shifts:
        load(world, shift)
    client = world.browser()
    filters = [
        {},
        {"tab": "meters"},
        {"unit": "C"},
        {"name": "temperature"},
        {"after": reports.LONG},
    ]
    direct = [ask(client, "devices", **params) for params in filters]
    assert [item["readings"] for item in direct[0]["devices"]] == [6, 1, 5]
    catch_up(world)
    # A current list must work without touching the individual measurements at all.
    world.pg.execute("REVOKE SELECT ON radio.measurement FROM example_read")
    try:
        assert [ask(client, "devices", **params) for params in filters] == direct
    finally:
        world.pg.execute("GRANT SELECT ON radio.measurement TO example_read")
    remove(world, shifts[-1].name)
    changed = ask(client, "devices")
    assert [item["readings"] for item in changed["devices"]] == [4, 5]
    catch_up(world)
    assert ask(client, "devices") == changed
    load(world, shifts[-1], "2")
    assert ask(client, "devices") == direct[0]
    catch_up(world)
    assert ask(client, "devices") == direct[0]

    # Replacing the same recording can withdraw a value. Never show the old one, even
    # between the load and the next worker pass.
    for _, row in shifts[-1].rows:
        row["protected"] = True
    load(world, shifts[-1], "3")
    protected = ask(client, "devices")
    assert [item["readings"] for item in protected["devices"]] == [4, 0, 5]
    assert protected["devices"][1]["last_measured"] is None
    catch_up(world)
    assert ask(client, "devices") == protected
