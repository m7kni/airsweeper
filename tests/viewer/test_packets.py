"""Packet list controls against a disposable search copy with invented reports."""

from typing import Any

import pytest
from starlette.testclient import TestClient

from tests.viewer import data
from tests.viewer.test_edits import World, change, world
from tests.viewer.test_refresh import load

__all__ = ["world"]
pytest_plugins = ["tests.test_listen_search"]


def ask(client: TestClient, count: bool = False, /, **filters: Any) -> dict:
    suffix = "/count" if count else ""
    response = client.get(f"/api/v1/packets{suffix}", params=filters)
    assert response.status_code == 200, response.text
    return response.json()


def test_packet_projection_and_filters(world: World) -> None:
    first = data.Recording("packet-first", "EX-First", data.EMPTY_HOUR, data.SENSOR)
    second = data.Recording("packet-second", "EX-Second", data.EMPTY_HOUR, data.SENSOR)
    first.heard("lora", 10, snr_db=0, decoded={
        "type": "PHY frame", "factor": 7, "payload_crc_present": True, "payload_checked": True,
        "text": "Example packet body", "frame_hex": "aabbccddeeff",
        "arbitrary": "Example unlisted field",
    })  # fmt: skip
    second.heard("lora", 12, snr_db=18, channel=2, decoded={
        "type": "PHY header", "factor": 8, "protected": True,
        "payload_crc_present": True, "payload_checked": False,
    })  # fmt: skip
    second.heard("lora", 16, snr_db=9, channel=2, decoded={"type": "PHY header"})
    load(world, first)
    load(world, second)
    client = world.browser()

    clear = ask(client, type="lora", sort="oldest")["items"][0]
    assert clear.get("freq_hz") == 433_000_000, "Packet list omitted the observed frequency"
    assert clear["snr_db"] == 0
    assert clear["receiver"] == "EX-First"
    assert clear["decoded_summary"] == {"type": "PHY frame", "factor": 7}
    assert not any(
        text in str(clear) for text in ("Example packet body", "aabbccddeeff", "unlisted")
    )
    change(client, "tag", True, clear["key"], tag="EX-Marked")

    newest, sealed, _ = ask(client, type="lora")["items"]
    assert sealed["encrypted"] and sealed["decoded_summary"] == {}
    assert sealed["snr_db"] == 18
    for filters, want in (
        ({"freq": 433_000_000, "receiver": "EX-First", "payload_checked": "true"}, [clear]),
        ({"receiver": "EX-Second", "encrypted": "true", "payload_checked": "false"}, [sealed]),
        ({"payload_checked": "unknown", "encrypted": "false"}, [newest]),
        ({"tag": "EX-Marked", "encrypted": "false"}, [clear]),
        ({"tag": "EX-Missing"}, []),
        ({"freq": 433_025_000}, [newest, sealed]),
    ):
        assert ask(client, type="lora", **filters)["items"] == want
        assert ask(client, True, type="lora", **filters) == {
            "count": len(want), "complete": True,
        }  # fmt: skip
    for bad in (
        {"sort": "random"},
        {"freq": "1.5"},
        {"encrypted": "yes"},
        {"payload_checked": "maybe"},
    ):
        assert client.get("/api/v1/packets", params=bad).status_code == 400


@pytest.mark.parametrize("sort", ["newest", "oldest", "frequency", "strongest"])
def test_packet_sorted_pages_hold_their_place(world: World, sort: str) -> None:
    r = data.Recording("packet-ties", "EX-Receiver", data.EMPTY_HOUR, data.SENSOR)
    r.heard("ax25", 1, channel=1, decoded={"address": "EX-Unmeasured"})
    r.heard("ax25", 2, snr_db=15, channel=2, decoded={"address": "EX-Strong"})
    # Same timestamp, channel and SNR. The source keys still decide a stable order.
    for index in range(62):
        r.heard("ax25", 3, snr_db=5, event_index=index, decoded={"address": f"EX-Tie-{index}"})
    r.heard("ax25", 4, snr_db=-1, channel=1, decoded={"address": "EX-Latest"})
    load(world, r)
    client = world.browser()
    filters = {"type": "ax25", "sort": sort}
    first = ask(client, **filters)
    assert len(first["items"]) == 60 and first["after"] == first["next"] and first["after"]
    if sort != "newest":  # Legacy newest-first links predate filter-bound continuations.
        reply = client.get("/api/v1/packets", params=filters | {
            "after": first["after"], "freq": 433_000_000,
        })  # fmt: skip
        assert reply.status_code == 410, "Packet continuation accepted a different filter"

    later = data.Recording("packet-arrival", "EX-Other", data.EMPTY_HOUR, data.SENSOR)
    later.heard("ax25", 3, snr_db=5, decoded={"address": "EX-Arrival"})
    load(world, later)
    last = ask(client, **filters, after=first["after"])
    assert last["after"] is None
    rows = first["items"] + last["items"]
    addresses = [row["address"] for row in rows]
    assert len(addresses) == 65 and set(addresses) == {
        "EX-Unmeasured", "EX-Strong", "EX-Latest", *(f"EX-Tie-{index}" for index in range(62)),
    }  # fmt: skip
    edges = {
        "newest": ("EX-Latest", "EX-Unmeasured"),
        "oldest": ("EX-Unmeasured", "EX-Latest"),
        "frequency": (None, "EX-Strong"),
        "strongest": ("EX-Strong", "EX-Unmeasured"),
    }
    start, end = edges[sort]
    assert addresses[-1] == end
    assert addresses[0] == start if start else addresses[0].startswith("EX-Tie-")
    if sort == "frequency":
        assert [r["freq_hz"] for r in rows] == [433_000_000] * 62 + [433_012_500] * 2 + [
            433_025_000
        ]
    if sort == "strongest":
        assert [r["snr_db"] for r in rows] == [15] + [5] * 62 + [-1, None]


def test_packet_summary_and_extra_filters(world: World) -> None:
    rec = data.Recording("packet-summary", "EX-Summary", data.EMPTY_HOUR, data.SENSOR)
    rec.heard(
        "meshtastic", 1, snr_db=14,
        decoded={
            "type": "PHY frame", "source": "EX-MS1", "destination": "EX-MS2",
            "portnum": 3, "hop_limit": 2, "text": "Example mesh text",
            "frame_hex": "aabbcc",
        },
        parties=[
            {"scheme": "meshtastic", "value": "EX-MS1", "role": "sender"},
            {"scheme": "meshtastic", "value": "EX-MS2", "role": "receiver"},
        ],
        measurements=[{"name": "temperature_C", "unit": "°C", "value": 21.5}],
    )  # fmt: skip
    rec.heard(
        "ramses2", 2, snr_db=8,
        decoded={"opcode": "02", "addresses": ["EX-A"], "variant": "sum-zero"},
        parties=[{"scheme": "ramses2", "value": "EX-A", "role": "address-0"}],
        measurements=[{"name": "temperature_C", "unit": "°C", "value": 21.5}],
    )  # fmt: skip
    rec.heard(
        "zwave", 3, snr_db=20,
        decoded={"home": "01020304", "source": 1, "destination": 5, "command_class": 0x25},
        parties=[{"scheme": "zwave", "value": "01020304/1", "role": "sender"}],
    )  # fmt: skip
    rec.heard("meshtastic", 4, decoded={"protected": True})
    load(world, rec)
    client = world.browser()

    mesh = next(row for row in ask(client, type="meshtastic")["items"] if not row["encrypted"])
    summary = {part["label"]: part["value"] for part in mesh["summary"]}
    assert summary["From"] == "EX-MS1" and summary["To"] == "EX-MS2"
    assert summary["Text"] == "Example mesh text"
    sealed = next(row for row in ask(client, type="meshtastic")["items"] if row["encrypted"])
    assert sealed["summary"] == []
    ram = ask(client, type="ramses2")["items"][0]
    assert {part["label"]: part["value"] for part in ram["summary"]}["Opcode"] == "02"
    assert any(part["label"] == "Temperature C" for part in ram["summary"])

    assert [r["key"] for r in ask(client, q="Example mesh")["items"]] == [mesh["key"]]
    assert [r["key"] for r in ask(client, id="EX-MS1")["items"]] == [mesh["key"]]
    assert [r["key"] for r in ask(client, id="meshtastic::EX-MS1")["items"]] == [mesh["key"]]
    zwave = ask(client, type="zwave")["items"][0]
    assert [r["key"] for r in ask(client, snr_min="19")["items"]] == [zwave["key"]]
    assert [r["key"] for r in ask(client, **{"field.opcode": "02"})["items"]] == [ram["key"]]
    assert [r["key"] for r in ask(client, **{"field.portnum": "3"})["items"]] == [mesh["key"]]
    assert [r["key"] for r in ask(client, **{"field.hop_limit>=": "2"})["items"]] == [mesh["key"]]
    assert ask(client, True, q="Example mesh") == {"count": 1, "complete": True}
    assert ask(client, True, snr_min="19")["count"] == 1
    assert client.get("/api/v1/packets", params={"snr_min": "nan"}).status_code == 400
    assert client.get("/api/v1/packets", params={"field.bad name": "1"}).status_code == 400


def test_zero_minimum_snr_filters_count_and_binds_cursor(world: World) -> None:
    rec = data.Recording("packet-snr-zero", "EX-Snr", data.EMPTY_HOUR, data.SENSOR)
    rec.heard("ax25", 1, snr_db=-3, decoded={"address": "EX-Below"})
    rec.heard("ax25", 2, decoded={"address": "EX-Missing"})
    rec.heard("ax25", 3, snr_db=0, decoded={"address": "EX-Zero"})
    for index in range(60):
        rec.heard("ax25", 4, snr_db=5, event_index=index, decoded={"address": f"EX-Pos-{index}"})
    load(world, rec)
    client = world.browser()

    assert ask(client, True, type="ax25", snr_min="0") == {"count": 61, "complete": True}
    first = ask(client, type="ax25", snr_min="0")
    assert len(first["items"]) == 60 and first["after"]
    second = ask(client, type="ax25", snr_min="0", after=first["after"])
    rows = first["items"] + second["items"]
    assert len(rows) == 61 and second["after"] is None
    assert {row["address"] for row in rows} == {"EX-Zero", *(f"EX-Pos-{i}" for i in range(60))}
    assert all(row["snr_db"] >= 0 for row in rows)

    for changed in ({}, {"snr_min": "1"}):
        reply = client.get(
            "/api/v1/packets",
            params={"type": "ax25", "after": first["after"], **changed},
        )
        assert reply.status_code == 410, "Newest-first cursor ignored a changed zero SNR filter"


def test_packet_identity_scheme_restricts_field_fallbacks(world: World) -> None:
    rec = data.Recording("packet-identity", "EX-Identity", data.EMPTY_HOUR, data.SENSOR)
    rec.heard(
        "meshtastic", 1, snr_db=10,
        decoded={"type": "PHY frame", "source": "EX-MS1"},
        parties=[{"scheme": "meshtastic", "value": "EX-MS1", "role": "sender"}],
    )  # fmt: skip
    rec.heard("aprs", 2, snr_db=11, decoded={"source": "EX-MS1"})
    load(world, rec)
    client = world.browser()

    mesh = ask(client, type="meshtastic")["items"][0]
    aprs = ask(client, type="aprs")["items"][0]
    assert ask(client, True, id="meshtastic::EX-MS1") == {"count": 1, "complete": True}
    assert [r["key"] for r in ask(client, id="meshtastic::EX-MS1")["items"]] == [mesh["key"]]
    assert {r["key"] for r in ask(client, id="EX-MS1")["items"]} == {
        mesh["key"],
        aprs["key"],
    }
    assert ask(client, True, id="EX-MS1") == {"count": 2, "complete": True}


def test_packet_identity_network_restricts_party_lookup(world: World) -> None:
    rec = data.Recording("packet-network", "EX-Network", data.EMPTY_HOUR, data.SENSOR)
    for second, network, snr in ((1, "EX-NET-A", 10), (2, "EX-NET-B", 11)):
        rec.heard(
            "meshtastic", second, snr_db=snr,
            decoded={"type": "PHY frame", "source": "EX-MS1", "network": network},
            parties=[{"scheme": "meshtastic", "network": network, "value": "EX-MS1", "role": "sender"}],
        )  # fmt: skip
    load(world, rec)
    client = world.browser()

    a = ask(client, id="meshtastic:EX-NET-A:EX-MS1")
    b = ask(client, id="meshtastic:EX-NET-B:EX-MS1")
    assert [row["snr_db"] for row in a["items"]] == [10]
    assert [row["snr_db"] for row in b["items"]] == [11]
    assert ask(client, True, id="meshtastic:EX-NET-A:EX-MS1") == {"count": 1, "complete": True}
    assert ask(client, True, id="meshtastic:EX-NET-B:EX-MS1") == {"count": 1, "complete": True}
    assert ask(client, id="meshtastic:EX-NET-C:EX-MS1")["items"] == []
    assert ask(client, True, id="meshtastic:EX-NET-C:EX-MS1") == {"count": 0, "complete": True}
    for identity in ("meshtastic::EX-MS1", "EX-MS1"):
        assert {row["snr_db"] for row in ask(client, id=identity)["items"]} == {10, 11}
        assert ask(client, True, id=identity) == {"count": 2, "complete": True}


def test_packet_field_equality_matches_array_members(world: World) -> None:
    rec = data.Recording("packet-field-array", "EX-Array", data.EMPTY_HOUR, data.SENSOR)
    rec.heard(
        "ramses2", 1, snr_db=8,
        decoded={"opcode": "02", "addresses": ["EX-A", "EX-B"], "variant": "sum-zero"},
    )  # fmt: skip
    rec.heard("zwave", 2, snr_db=9, decoded={"home": "01020304", "source": 1})
    load(world, rec)
    client = world.browser()

    ram = ask(client, type="ramses2")["items"][0]
    zwave = ask(client, type="zwave")["items"][0]
    assert ask(client, True, **{"field.addresses": "EX-A"}) == {"count": 1, "complete": True}
    assert [r["key"] for r in ask(client, **{"field.addresses": "EX-A"})["items"]] == [ram["key"]]
    assert ask(client, True, **{"field.home": "01020304"}) == {"count": 1, "complete": True}
    assert [r["key"] for r in ask(client, **{"field.home": "01020304"})["items"]] == [zwave["key"]]
