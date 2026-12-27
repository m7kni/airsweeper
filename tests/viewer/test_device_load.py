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
from tests.viewer.test_refresh import catch_up, load, on, remove

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def list_queries(monkeypatch: pytest.MonkeyPatch, *, loading: bool) -> list[str]:
    """Check the SQL sent on opening the screen even on runners without PostgreSQL."""
    conn = MagicMock()
    cursor = AsyncMock()
    conn.execute = AsyncMock()

    def rows() -> list[dict[str, str]]:
        if loading and b"viewer_derived.loaded" in cursor.execute.await_args.args[0]:
            return [{"recording": "00000000-0000-0000-0000-000000000001"}]
        return []

    cursor.fetchall.side_effect = rows
    conn.cursor.return_value = nullcontext(cursor)
    db = SimpleNamespace(read=lambda: nullcontext(conn))
    app = SimpleNamespace(state=SimpleNamespace(db=db))
    monkeypatch.setattr(devices, "_there", AsyncMock())
    monkeypatch.setattr(refresh, "existing", AsyncMock(side_effect=lambda _, *tables: set(tables)))
    monkeypatch.setattr(refresh, "status", AsyncMock(return_value={"loading": loading}))
    request = Request({"type": "http", "app": app, "query_string": b""})
    assert asyncio.run(devices.devices(request)).status_code == 200
    cursor.execute.assert_awaited()
    return [call.args[0].decode() for call in cursor.execute.await_args_list]


def test_device_list_during_import(monkeypatch: pytest.MonkeyPatch) -> None:
    queries = list_queries(monkeypatch, loading=True)
    assert any("viewer_derived.device_total" in query for query in queries), (
        "an import discards all current device totals"
    )


def test_device_list_history_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    for query in list_queries(monkeypatch, loading=False):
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

    # A range covering every shift forces an independent count from the reports.
    def from_reports() -> list[dict]:
        return [
            ask(client, "devices", **params, **{"from": "2026-01-01T00:00:00Z"})
            for params in filters
        ]

    direct = from_reports()
    assert [ask(client, "devices", **params) for params in filters] == direct
    assert [item["readings"] for item in direct[0]["devices"]] == [6, 1, 5]
    catch_up(world)
    # A current list must work without touching the individual measurements at all.
    world.pg.execute("REVOKE SELECT ON radio.measurement FROM example_read")
    try:
        assert [ask(client, "devices", **params) for params in filters] == direct
    finally:
        world.pg.execute("GRANT SELECT ON radio.measurement TO example_read")
    # A pending message-only recording must not send the reader back through old reports.
    world.load("unrelated", ("EX message", 12))
    world.pg.execute("ALTER TABLE radio.event_party ENABLE ROW LEVEL SECURITY")
    try:
        assert [ask(client, "devices", **params) for params in filters] == direct
    finally:
        world.pg.execute("ALTER TABLE radio.event_party DISABLE ROW LEVEL SECURITY")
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
    uid = world.pg.execute(
        "SELECT uid FROM radio.recording ORDER BY start DESC LIMIT 1"
    ).fetchone()[0]
    on(world, lambda db: refresh._failed(db, "devices", uid, None, ValueError()))
    assert [ask(client, "devices", **params) for params in filters] == from_reports()
    protected = ask(client, "devices")
    assert [item["readings"] for item in protected["devices"]] == [4, 0, 5]
    assert protected["devices"][1]["last_measured"] is None
    world.pg.execute("UPDATE viewer_derived.loaded SET retry=now() WHERE step='devices'")
    catch_up(world)
    assert ask(client, "devices") == protected
