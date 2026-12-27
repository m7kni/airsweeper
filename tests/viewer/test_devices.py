"""Counts, last readings and packet filters against the real search copy, using invented rows."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from airsweeper import listen_search
from airsweeper.viewer import create_app
from airsweeper.viewer.api.devices import _packet
from airsweeper.viewer.settings import Settings
from tests.viewer.data import devices, servers

pytest_plugins = ["tests.test_listen_search"]


@pytest.fixture
def browser(postgres, tmp_path: Path) -> Iterator[TestClient]:
    pg, dsn = postgres
    listen_search.initialise(pg)
    devices.fill(pg, tmp_path)
    reader = servers.reader(pg, dsn.read_text())
    settings = Settings("127.0.0.1", 8765, ("localhost",), reader, "", {}, None, (), "")
    with TestClient(create_app(settings), "http://localhost") as client:
        yield client


def ask(client: TestClient, endpoint: str, **filters: str) -> Any:
    response = client.get(f"/api/v1/{endpoint}", params=filters)
    assert response.status_code == 200, response.text
    return response.json()


def test_receptions_and_readings_are_different(browser: TestClient) -> None:
    sealed = ask(browser, "devices", tab="meters", device=devices.METER)
    [meter] = sealed["devices"]
    assert (meter["receptions"], meter["readings"], meter["last_measured"]) == (12, 0, None)
    assert not sealed["series"]
    assert {r["reading_state"] for r in sealed["recent"]} == {"encrypted"}
    assert meter["last_heard"]["checked"] == "passed"
    assert meter["last_heard"]["unit"] is None

    found = ask(browser, "devices", tab="meters", device=devices.STATES)
    [other] = found["devices"]
    assert (other["receptions"], other["readings"]) == (5, 1)
    assert [(r["reading_state"], r["checked"], r["value"], r["unit"]) for r in found["recent"]] == [
        ("encrypted", "passed", None, None), ("not_decoded", "none", None, None),
        ("not_decoded", "failed", None, None), ("missing", "passed", None, None),
        ("measured", "passed", 0, "Wh"),
    ]  # fmt: skip
    newest, *_, measured = found["recent"]
    assert other["last_heard"] == newest
    assert other["last_measured"] == measured
    assert newest["t"] > measured["t"]
    [series] = found["series"]
    [point] = series["points"]
    assert point["value"] == 0
    assert (point["key"], point["recording"]) == (measured["key"], measured["recording"])
    source = ask(browser, "items/" + point["key"], recording=point["recording"])
    assert source["key"] == measured["key"]

    assert ask(browser, "devices", tab="sensors", device=devices.METER)["devices"] == []
    sparse = ask(browser, "devices", tab="sensors", device=devices.SPARSE)
    assert [
        (s["name"], s["unit"], [p["value"] for p in s["points"]]) for s in sparse["series"]
    ] == [
        ("temperature", "C", [0, 5, 10, 15]),
        ("temperature", "F", [52]),
    ]
    filtered = ask(browser, "devices", tab="sensors", device=devices.SPARSE,
                   name="temperature", unit="C", **{"from": "2026-02-01T08:00Z", "to": "2026-02-01T12:00Z"})  # fmt: skip
    [celsius] = filtered["series"]
    assert [p["value"] for p in celsius["points"]] == [5, 10]
    assert (filtered["devices"][0]["receptions"], filtered["devices"][0]["readings"]) == (3, 2)
    assert (
        ask(browser, "devices", tab="sensors", device=devices.SPARSE, name="humidity")["series"]
        == []
    )
    [long] = ask(browser, "devices", tab="sensors", device=devices.LONG)["series"]
    assert [(p["value"], p["break_before"]) for p in long["points"]] == [
        (0, False),
        (1, False),
        (2, True),
        (3, False),
        (4, True),
        (5, False),
    ]


def test_packets_filter_only_metadata_shown_in_the_list(browser: TestClient) -> None:
    rows = ask(browser, "packets", type="ax25")["items"]
    assert [
        (r["symbol_rate"], r["variant"], r["address"], r["path"], r["checked"]) for r in rows
    ] == [
        (9600, "EX B", "EX04", ["EX05"], "passed"),
        (1200, "EX A", "EX01", ["EX02"], "none"),
        (1200, "EX A", "EX01", ["EX02", "EX03"], "failed"),
    ]
    for query, want in [
        ({"symbol_rate": "9600"}, rows[:1]),
        ({"variant": "EX B"}, rows[:1]),
        ({"address": "EX04"}, rows[:1]),
        ({"path": "EX03"}, rows[2:]),
        (
            {
                "check": "none",
                "symbol_rate": "1200",
                "variant": "EX A",
                "address": "EX01",
                "path": "EX02",
            },
            rows[1:2],
        ),
        ({"path": "/invented/recordings/device-20.iq"}, []),
    ]:
        assert ask(browser, "packets", type="ax25", **query)["items"] == want
        assert ask(browser, "packets/count", type="ax25", **query) == {
            "count": len(want),
            "complete": True,
        }
    assert {"fields", "raw", "text", "id"}.isdisjoint(rows[0])
    [report] = ask(browser, "packets", type="aprs")["items"]
    assert report["symbol_rate"] is None  # a position's speed is not the wire rate
    meters = ask(browser, "packets", type="wmbus")["items"]
    assert sum(row["encrypted"] for row in meters) == 13
    lora = ask(browser, "packets", type="lora")["items"]
    assert [(r["checked"], r["payload_check"]) for r in lora] == [
        ("none", {"present": None, "passed": None}),
        ("passed", {"present": True, "passed": True}),
        ("passed", {"present": True, "passed": None}),
        ("passed", {"present": False, "passed": None}),
    ]


def test_packet_distinguishes_unavailable_path() -> None:
    """The list can say why it does not show a path without depending on the hops."""
    frame = {
        "key": "a" * 64, "recording": "b" * 32, "t": "2026-02-01T20:00Z",
        "type": "il2p", "kind": "frame", "checked": "none", "path": None, "mp3": None,
        "fields": {"decoded": {"address": "EX06", "symbol_rate": 4800}},
    }  # fmt: skip
    encrypted = _packet(frame | {"encrypted": True})
    clear = _packet(frame | {"encrypted": False})
    assert encrypted.get("path_hidden") is True
    assert clear.get("path_hidden") is False
    for row in (encrypted, clear):
        assert (row["path"], row["address"], row["symbol_rate"], row["checked"]) == (
            [], "EX06", 4800, "none",
        )  # fmt: skip


def test_device_and_packet_report_states(browser: TestClient) -> None:
    found = ask(browser, "devices", tab="sensors", device=devices.REPORTS)
    [device] = found["devices"]
    assert (device["receptions"], device["readings"]) == (3, 1)
    assert device["last_heard"]["reading_state"] == "encrypted"
    assert device["last_measured"]["value"] == 0
    assert [(r["reading_state"], r["value"], r["unit"], r["checked"]) for r in found["recent"]] == [
        ("encrypted", None, None, "passed"), ("encrypted", None, None, "passed"),
        ("measured", 0, "C", "passed"),
    ]  # fmt: skip
    [series] = found["series"]
    assert [point["value"] for point in series["points"]] == [0]

    packets = ask(browser, "packets", type="il2p")["items"]
    assert [(r["address"], r["encrypted"], r["path"], r["symbol_rate"]) for r in packets] == [
        ("EX10", True, [], None), ("EX08", True, [], 4800), ("EX06", False, ["EX07"], 2400),
    ]  # fmt: skip
    for query, want in [
        ({"path": "EX09"}, []), ({"symbol_rate": "9600"}, []), ({"path": "EX07"}, packets[2:]),
        ({"address": "EX08", "variant": "EX Frame", "check": "passed", "symbol_rate": "4800"}, packets[1:2]),
    ]:  # fmt: skip
        assert ask(browser, "packets", type="il2p", **query)["items"] == want
        assert ask(browser, "packets/count", type="il2p", **query) == {
            "count": len(want),
            "complete": True,
        }
