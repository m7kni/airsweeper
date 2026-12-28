"""A short check alone cannot confirm a tyre reading. All reports are invented."""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace

from tests.viewer.data import devices
from tests.viewer.test_alerts import enable, inbox, preview
from tests.viewer.test_devices import ask
from tests.viewer.test_edits import World, world
from tests.viewer.test_refresh import catch_up, load

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def test_unconfirmed_tyre(world: World) -> None:
    client = world.browser()
    rule: dict = {"name": "Checked tyres", "search": {"q": "check:passed routine:yes"}}
    enable(client, **rule)
    reports = devices.tyres()
    load(world, replace(reports, rows=reports.rows[-1:]))
    catch_up(world)
    preview(client, rule, 0)
    assert inbox(client)["Checked tyres"]["unread"] is None
    assert ask(client, "devices")["devices"] == []
    [lone] = ask(client, "search", q="routine:yes check:none")["items"]
    load(world, reports, version="2")
    catch_up(world)
    with closing(sqlite3.connect(world.folder / f"{reports.name}-1.db")) as source:
        passed, fields = source.execute(
            "SELECT passed,fields FROM messages ORDER BY utc DESC LIMIT 1"
        ).fetchone()
        assert passed == 1 and json.loads(fields)["decoded"]["certainty"] == "unconfirmed"
    weak, *pair = ask(client, "search", q="routine:yes")["items"]
    assert weak["checked"] == "none", "A lone tyre report passed as confirmed"
    assert weak["unconfirmed"] and weak["key"] == lone["key"]
    assert [r["checked"] for r in pair] == ["passed", "passed"]
    item = ask(client, "items/" + weak["key"], recording=weak["recording"])
    assert item["unconfirmed"]
    assert item["checks"]["payload"][0]["value"] == "none"
    event = ask(client, "sweep/events", hz=str(reports.centre))["events"][0]
    assert event["unconfirmed"] and event["checked"] == "none"
    overlay = ask(client, f"recordings/{weak['recording']}/overlay-source", key=weak["key"])
    assert overlay["item"]["unconfirmed"] and overlay["item"]["checked"] == "none"
    assert ask(client, "search/count", q="check:passed routine:yes")["count"] == 2
    counts = ask(
        client, "summary/counts", **{"from": "2026-02-06T00:00Z", "to": "2026-02-06T01:00Z"}
    )
    assert {c["checked"]: c["events"] for c in counts["checks"]} == {"passed": 2, "none": 1}
    [sensor] = ask(client, "devices")["devices"]
    assert sensor["readings"] == sensor["receptions"] == 2
    preview(client, rule, 2)
    unread = inbox(client)["Checked tyres"]["unread"]
    assert unread["count"] == 2
    assert {r["key"] for r in unread["items"]} == {r["key"] for r in pair}
