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
    assert [item["readings"] for item in direct[0]["devices"]] == [1, 6, 5, 2]
    assert direct[0]["devices"][1]["interval_s"] == 90  # exclude gaps between recordings
    catch_up(world)
    # A current list must work without touching the individual measurements at all.
    world.pg.execute("REVOKE SELECT ON radio.measurement FROM example_read")
    try:
        assert [ask(client, "devices", **params) for params in filters] == direct
    finally:
        world.pg.execute("GRANT SELECT ON radio.measurement TO example_read")
    remove(world, shifts[-1].name)
    changed = ask(client, "devices")
    assert [item["readings"] for item in changed["devices"]] == [4, 5, 2]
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
    assert [item["readings"] for item in protected["devices"]] == [0, 4, 5, 2]
    assert protected["devices"][0]["last_measured"] is None
    catch_up(world)
    assert ask(client, "devices") == protected


def test_newest_device_pages_and_multiple_tunings(world: World) -> None:
    recording = reports._rows()[0]
    recording.rows.clear()
    for i in range(61):
        scheme = "example" if i == 0 else "sensor"
        device = {"scheme": scheme, "value": f"EX-{max(1, i):02}", "role": "device"}
        recording.heard("sensor", max(1, i), channel=i, parties=[device],
                        measurements=[{"name": "speed", "unit": "m/s", "value": 0}])  # fmt: skip
    # One frame at neighbouring tunings, a different frame and a repeat a minute later.
    for offset, value, second in [(0, 1, 120), (1500, 1, 120), (3000, 2, 120), (0, 0, 180)]:
        recording.heard("sensor", second, frequency_hz=recording.centre + offset,
                        parties=[device], measurements=[{"name": "speed", "unit": "m/s", "value": value}])  # fmt: skip
    load(world, recording)
    client = world.browser()

    def pages():
        first = ask(client, "devices", unit="m/s")
        second = ask(client, "devices", unit="m/s", after=first["next"])
        assert second["next"] is None
        return first["devices"] + second["devices"]

    detail = ask(client, "devices", device="sensor::EX-60")
    assert sorted(r["value"] for r in detail["recent"]) == [0, 0, 1, 2]
    assert sorted(p["value"] for p in detail["series"][0]["points"]) == [0, 0, 1, 2]
    direct = pages()
    assert [d["device"]["id"] for d in direct] == [
        *(f"sensor::EX-{i:02}" for i in range(60, 0, -1)), "example::EX-01",
    ]  # fmt: skip
    newest = direct[0]
    assert newest["receptions"] == newest["readings"] == 4
    assert newest["last_heard"] == newest["last_measured"]
    assert newest["last_measured"]["value"] == 0
    assert newest["freq_hz"] == recording.centre
    catch_up(world)
    assert pages() == direct
