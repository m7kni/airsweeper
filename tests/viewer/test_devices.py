"""Counts, last readings and packet filters against the real search copy, using invented rows."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from starlette.testclient import TestClient

from airsweeper import listen_search
from airsweeper.viewer import create_app
from airsweeper.viewer.api.packets import _packet
from airsweeper.viewer.refresh import devices as totals
from airsweeper.viewer.settings import Settings
from tests.viewer import data
from tests.viewer.data import devices, servers
from tests.viewer.test_edits import World, world
from tests.viewer.test_refresh import catch_up, load

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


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
    assert meter["last_heard"]["protection"] == "encrypted"
    assert {r["protection"] for r in sealed["recent"]} == {"encrypted"}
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
    found = ask(browser, "devices", tab="meters", device=devices.DEFAULT)
    [default] = found["devices"]
    assert (default["receptions"], default["readings"]) == (1, 1)
    assert default["last_measured"]["value"] == 7
    assert default["last_heard"]["protection"] == "default_key"
    assert default["last_measured"]["protection"] == "default_key"
    assert [r["reading_state"] for r in found["recent"]] == ["measured"]
    assert [r["protection"] for r in found["recent"]] == ["default_key"]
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


def test_sensor_history_keeps_extremes_and_zooms_to_sources(browser: TestClient) -> None:
    query = {"device": devices.BUSY, "name": "temperature", "unit": "C"}
    result = ask(browser, "devices", **query)
    [sensor] = result["devices"]
    assert sensor["readings"] == sensor["receptions"] == 300
    assert sensor["last_heard"]["name"] == "temperature_C"
    assert sensor["last_heard"]["value"] == 104
    assert sensor["also_heard"]["unit"] == "Pa"
    assert {row["name"] for row in result["recent"]} == {"temperature_C"}
    [series] = result["series"]
    early, late = series["buckets"]
    assert [(b["min"], b["max"], b["samples"]) for b in (early, late)] == [
        (-48, 101, 150), (-45, 104, 150),
    ]  # fmt: skip
    assert early["until"] < late["t"]
    zoom = ask(browser, "devices", **query, **{"from": early["t"], "to": early["until"]})
    [series] = zoom["series"]
    assert [p["value"] for p in series["points"]] == list(range(-48, 102))
    assert series["points"][-1]["key"] == zoom["recent"][0]["key"]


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


def test_packet_rate_tolerance_and_earlier_match(postgres, browser: TestClient) -> None:
    pg, _ = postgres
    pg.execute("""WITH original AS (SELECT * FROM event WHERE protocol_id=(
        SELECT id FROM protocol WHERE name='ax25') ORDER BY t DESC LIMIT 1)
        INSERT INTO event(t,freq_hz,uid,event_key_bytes,recording_id,protocol_id,decoder_id,
            kind,checked,fields)
        SELECT t+n*interval '1 second',freq_hz,left(k,32)::uuid,decode(k,'hex'),recording_id,
            protocol_id,decoder_id,kind,checked,
            jsonb_build_object('symbol_rate',CASE WHEN n=1 THEN 1370.375 ELSE 1371 END)
        FROM original,(SELECT n,encode(sha256(int8send(n)),'hex') k FROM generate_series(1,90) n) a""")
    query = {"type": "ax25", "symbol_rate": "1370"}
    assert ask(browser, "packets", **query)["items"] == []
    selected = {**query, "tolerance": "0.5"}
    [match] = ask(browser, "packets", **selected)["items"]
    assert match["symbol_rate"] == 1370.375
    assert ask(browser, "packets/count", **selected) == {"count": 1, "complete": True}
    assert ask(browser, "packets", type="ax25", symbol_rate="1370.375")["items"] == [match]
    for tolerance in ("-1", "nan", "inf"):
        assert (
            browser.get("/api/v1/packets", params={**query, "tolerance": tolerance}).status_code
            == 400
        )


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


def test_new_sensor_protocols_appear_in_devices(world: World) -> None:
    rec = data.Recording("device-protocols", "EX-Radio", data.EMPTY_HOUR, data.SENSOR)
    rec.heard("ble-adv", 1, decoded={"pdu_type": "ADV_IND", "adva": "EX-BLE"},
              parties=[{"scheme": "ble-addr", "value": "EX-BLE", "role": "sender"}])  # fmt: skip
    rec.heard("meshcore", 2, decoded={"route_type": 1},
              parties=[{"scheme": "meshcore", "value": "EX-MC", "role": "sender"}])  # fmt: skip
    rec.heard("ieee802154", 3, decoded={"protocol": "zigbee"},
              parties=[{"scheme": "eui64", "value": "EX-EUI", "role": "sender"}])  # fmt: skip
    rec.heard("ieee802154", 4, decoded={"protocol": "zigbee"},
              parties=[{"scheme": "802.15.4-short", "value": "EX-SHORT", "role": "sender"}])  # fmt: skip
    rec.heard("dect", 5, decoded={"rfpi": "EX-RFPI"},
              parties=[{"scheme": "dect-rfpi", "value": "EX-RFPI", "role": "sender"}])  # fmt: skip
    load(world, rec)
    catch_up(world)
    client = world.browser()
    assert totals.STEP == "devices-v5"

    def ids() -> set[str]:
        return {row["device"]["id"] for row in ask(client, "devices")["devices"]}

    expected = {
        "ble-addr::EX-BLE", "meshcore::EX-MC", "eui64::EX-EUI",
        "802.15.4-short::EX-SHORT", "dect-rfpi::EX-RFPI",
    }  # fmt: skip
    assert expected <= ids()
    # Simulate an existing copy refreshed by devices-v4 before these roles were recognised.
    uid = UUID(hex=rec.source["uid"][:32])
    stamp = world.pg.execute(
        "SELECT stamp FROM viewer_derived.loaded WHERE step=%s AND recording=%s",
        (totals.STEP, uid),
    ).fetchone()[0]
    assert stamp

    def stored() -> set[str]:
        return {
            f"{scheme}::{device}"
            for scheme, device in world.pg.execute(
                "SELECT DISTINCT scheme,device FROM viewer_derived.device_total WHERE recording=%s",
                (uid,),
            ).fetchall()
        }

    assert expected <= stored()
    world.pg.execute("DELETE FROM viewer_derived.device_total WHERE recording=%s", (uid,))
    world.pg.execute(
        "DELETE FROM viewer_derived.loaded WHERE step=%s AND recording=%s", (totals.STEP, uid)
    )
    world.pg.execute(
        "INSERT INTO viewer_derived.loaded(step,recording,stamp) VALUES('devices-v4',%s,%s)",
        (uid, stamp),
    )
    assert expected.isdisjoint(stored())
    assert world.pg.execute(
        "SELECT step FROM viewer_derived.loaded WHERE recording=%s AND step IN ('devices-v4',%s) ORDER BY step",
        (uid, totals.STEP),
    ).fetchall() == [("devices-v4",)]
    catch_up(world)
    assert expected <= stored()
    assert expected <= ids()
    assert world.pg.execute(
        "SELECT step FROM viewer_derived.loaded WHERE recording=%s AND step IN ('devices-v4',%s) ORDER BY step",
        (uid, totals.STEP),
    ).fetchall() == [(totals.STEP,)]
