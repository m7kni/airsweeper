"""Opening Devices should not re-read the reports the worker has already counted."""

import asyncio
import re
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
from starlette.requests import Request

from airsweeper.viewer import refresh
from airsweeper.viewer.api import devices
from airsweeper.viewer.refresh import devices as totals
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


def test_empty_device_recording_uses_current_party_counts(world: World) -> None:
    recording = reports._rows()[0]
    recording.rows.clear()
    recording.heard("example", 1, decoded={"type": "state"})
    load(world, recording)
    catch_up(world)
    client = world.browser()
    # An upgrade can leave the device step behind the other summaries. Neither
    # the list nor the worker needs the individual reports to rule this file out.
    world.pg.execute("DELETE FROM viewer_derived.loaded WHERE step=%s", (totals.STEP,))
    world.pg.execute("REVOKE SELECT ON radio.event_party FROM example_edit,example_read")
    try:
        assert ask(client, "devices")["devices"] == []
        catch_up(world)
        assert world.pg.execute(
            "SELECT stamp IS NOT NULL AND failed IS NULL FROM viewer_derived.loaded WHERE step=%s",
            (totals.STEP,),
        ).fetchall() == [(True,)]
    finally:
        world.pg.execute("GRANT SELECT ON radio.event_party TO example_edit,example_read")

    # The same file can gain reports. Its old party counts no longer prove absence.
    load(world, reports._rows()[0], "2")
    [meter] = ask(client, "devices", tab="meters", device=reports.METER)["devices"]
    assert meter["receptions"] == 12
    expected = ask(client, "devices", tab="meters")
    assert meter in expected["devices"]
    catch_up(world)
    assert ask(client, "devices", tab="meters") == expected
    load(world, recording, "3")
    assert ask(client, "devices", tab="meters")["devices"] == []
    catch_up(world)
    assert ask(client, "devices", tab="meters")["devices"] == []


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
    hour = {"from": "2026-02-01T08:00Z", "to": "2026-02-01T09:00Z"}
    timed = ask(client, "devices", **hour)
    assert [item["readings"] for item in direct[0]["devices"]] == [1, 6, 5, 2]
    assert direct[0]["devices"][1]["interval_s"] == 90  # exclude gaps between recordings
    catch_up(world)
    # Work queued for a receiver has not changed the copy the viewer actually reads.
    world.pg.execute("INSERT INTO radio.harvest_plan(plan) VALUES('example')")
    world.pg.execute("""INSERT INTO radio.harvest_job(plan,ordinal,cost,memory_mib,threads,state)
        VALUES('example',1,1,1,1,'ready')""")
    assert ask(client, "devices", **hour) == timed
    assert timed["devices"][0]["readings"] == 2
    assert ask(client, "packets/count", type="ax25", check="none") == {"count": 1, "complete": True}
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
    uid = UUID(hex=shifts[-1].source["uid"][:32])

    async def fail(db):
        async with db.read() as conn:
            stamp = await refresh._stamp(conn, uid)
        assert stamp
        await refresh._failed(db, totals.STEP, uid, stamp, ValueError())
        async with db.read() as conn:
            due, _ = await refresh._due(conn)
            assert (totals.STEP, uid, stamp) not in due

    on(world, fail)
    assert [ask(client, "devices", **params) for params in filters] == from_reports()
    protected = ask(client, "devices")
    assert [item["readings"] for item in protected["devices"]] == [0, 4, 5, 2]
    assert protected["devices"][0]["last_measured"] is None
    world.pg.execute("UPDATE viewer_derived.loaded SET retry=now() WHERE step=%s", (totals.STEP,))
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


def test_upgrade_rebuilds_devices_for_default_key_meter(world: World) -> None:
    shifts = reports._rows()
    load(world, shifts[0])
    catch_up(world)
    uid = UUID(hex=shifts[0].source["uid"][:32])
    client = world.browser()
    before = ask(client, "devices", tab="meters", device=reports.DEFAULT)
    assert before["devices"][0]["readings"] == 1
    assert before["devices"][0]["last_measured"]["value"] == 7
    # Simulate a search copy whose loaded stamp and cached totals came from devices-v4,
    # when a default-key meter reading was still classified as encrypted. The step bump
    # must make the worker rebuild the totals and remove the stale previous-step row.
    stamp = world.pg.execute(
        "SELECT stamp FROM viewer_derived.loaded WHERE step=%s AND recording=%s",
        (totals.STEP, uid),
    ).fetchone()[0]
    assert stamp
    world.pg.execute(
        "DELETE FROM viewer_derived.device_total WHERE recording=%s AND device=%s AND measured",
        (uid, "EX-Default"),
    )
    world.pg.execute(
        "UPDATE viewer_derived.device_total SET encrypted=true WHERE recording=%s AND device=%s",
        (uid, "EX-Default"),
    )
    world.pg.execute(
        "DELETE FROM viewer_derived.loaded WHERE recording=%s AND step=%s", (uid, totals.STEP)
    )
    world.pg.execute(
        "INSERT INTO viewer_derived.loaded(step,recording,stamp) VALUES(%s,%s,%s)",
        ("devices-v4", uid, stamp),
    )
    before_catch_up = ask(client, "devices", tab="meters", device=reports.DEFAULT)
    assert before_catch_up["devices"][0]["readings"] == 1
    assert before_catch_up["devices"][0]["last_measured"]["value"] == 7
    assert [r["reading_state"] for r in before_catch_up["recent"]] == ["measured"]
    catch_up(world)
    assert world.pg.execute(
        "SELECT step FROM viewer_derived.loaded WHERE recording=%s AND step IN ('devices-v4',%s) ORDER BY step",
        (uid, totals.STEP),
    ).fetchall() == [(totals.STEP,)]
    [meter] = [
        one
        for one in ask(client, "devices", tab="meters")["devices"]
        if one["device"]["id"] == reports.DEFAULT
    ]
    assert meter["readings"] == 1
    assert (meter["last_measured"]["value"], meter["last_measured"]["reading_state"]) == (
        7,
        "measured",
    )
    after = ask(client, "devices", tab="meters", device=reports.DEFAULT)
    assert after["devices"][0]["readings"] == 1
    assert after["devices"][0]["last_measured"]["value"] == 7
    assert [r["reading_state"] for r in after["recent"]] == ["measured"]
    assert after == before_catch_up
    assert world.pg.execute(
        "SELECT count(*) FROM viewer_derived.device_total WHERE recording=%s AND device=%s AND measured",
        (uid, "EX-Default"),
    ).fetchone() == (1,)
