"""Telemetry and device roles through the search-copy loader, worker and viewer API."""

from datetime import UTC, datetime

import pytest

from airsweeper.viewer.api import devices as device_api
from tests.viewer.data import Recording, devices
from tests.viewer.test_day import publish, read
from tests.viewer.test_devices import ask
from tests.viewer.test_edits import World, world
from tests.viewer.test_refresh import load, remove

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def test_unattributed_telemetry(world: World) -> None:
    recording = devices.telemetry()
    load(world, recording)
    client = world.browser()
    endpoint = "/api/v1/devices"
    reply = client.get(endpoint, params={"tab": "telemetry"})
    assert reply.status_code == 200, "Devices API does not expose unattributed telemetry"
    data = reply.json()
    assert [(row["protocol"], row["freq_hz"]) for row in data["channels"]] == [
        ("example-telemetry", devices.TELEMETRY_HZ),
        ("si443x", devices.TELEMETRY_HZ),
        ("si443x", devices.TELEMETRY_HZ + 12_500),
    ]
    group = {"tab": "telemetry", "protocol": "si443x", "freq_hz": str(devices.TELEMETRY_HZ)}
    detail = ask(client, "devices", **group)
    [temperature, voltage] = detail["channels"][0]["metrics"]
    assert temperature == {
        "name": "temperature_C",
        "unit": "C",
        "readings": 2,
        "min": 15,
        "max": 27,
    }
    assert voltage == {"name": "voltage", "unit": "V", "readings": 2, "min": 0, "max": 12}
    [series] = ask(client, "devices", **group, unit="V")["series"]
    assert [p["value"] for p in series["points"]] == [0, 12]
    assert all(p["recording"] == recording.source["uid"][:32] for p in series["points"])
    [series] = ask(client, "devices", **group, name="temperature", unit="C")["series"]
    assert [p["value"] for p in series["points"]] == [15, 27]
    assert ask(client, "devices", **group, name="temperature", unit="V")["channels"] == []
    assert (
        ask(client, "devices", **group, unit="V", to="2026-03-05T00:00:20Z")["series"][0][
            "readings"
        ]
        == 1
    )
    remove(world, recording.name)
    assert ask(client, "devices", **group)["channels"] == []


def test_attributed_telemetry_roles(world: World) -> None:
    recording = devices.telemetry()
    load(world, recording)
    client = world.browser()
    expected = {
        "ramses2", "zwave", "knx-individual", "enocean", "sigfox", "802.15.4-short",
        "lorawan", "meshtastic", "nav-ident",
    }  # fmt: skip

    def sensors(**filters):
        return {
            entry["device"]["scheme"]: entry
            for entry in ask(client, "devices", **filters)["devices"]
        }

    direct = sensors()
    assert direct.keys() == expected, "Device list omits non-device telemetry roles"
    assert all(row["readings"] == row["receptions"] == 1 for row in direct.values())
    [series] = ask(client, "devices", device="ramses2::EX-Test")["series"]
    assert [p["value"] for p in series["points"]] == [3]
    publish(world)
    assert sensors() == direct
    assert sensors(**{"from": "2026-03-05T00:00:00Z"}) == direct
    page = read(client, "2026-03-05")["page"]
    assert page["first"]["device"]["total"] == 9
    assert all(row["total"] == 9 and row["reports"] == 1 for row in page["devices"])
    assert {row["scheme"] for row in page["devices"]} <= expected


def test_ramses_measurement_owner(world: World) -> None:
    day = "2026-03-05"
    recording = Recording(
        "ramses-reading",
        "EX-Receiver",
        datetime.fromisoformat(day).replace(tzinfo=UTC),
        devices.TELEMETRY_HZ,
    )
    # The home reader emits three-byte hex addresses and no per-reading party.
    recording.heard(
        "ramses2", 10, check="sum8 sum-zero", decoded={
            "type": "information", "variant": "sum-zero", "opcode": "30c9",
            "parties": [
                {"scheme": "ramses2", "value": "13a579", "role": "address-0"},
                {"scheme": "ramses2", "value": "27c568", "role": "address-1"},
            ],
            "measurements": [{"name": "temperature_0_0", "value": 20.5, "unit": "°C"}],
        },
    )  # fmt: skip
    load(world, recording)
    assert world.pg.execute("""SELECT p.scheme,p.value,m.name,m.value,m.unit
        FROM radio.measurement m LEFT JOIN radio.party p ON p.id=m.party_id""").fetchall() == [
        ("ramses2", "13a579", "temperature_0_0", 20.5, "°C")
    ], "RAMSES II address-0 did not own its measurement"

    publish(world)
    client = world.browser()
    device = "ramses2::13a579"
    [series] = ask(client, "devices", device=device)["series"]
    assert [point["value"] for point in series["points"]] == [20.5]
    assert ask(client, "devices", device="ramses2::27c568")["series"] == []
    assert {row["id"]: row["reports"] for row in read(client, day)["page"]["devices"]} == {
        device: 1,
        "ramses2::27c568": 1,
    }


def test_ramses_measurement_owner_boundaries(world: World) -> None:
    recording = Recording(
        "ramses-boundaries",
        "EX-Receiver",
        datetime(2026, 3, 5, tzinfo=UTC),
        devices.TELEMETRY_HZ,
    )
    first = {"scheme": "ramses2", "value": "13a579", "role": "address-0"}
    other = {**first, "value": "27c568", "role": "address-1"}
    sender = {"scheme": "example", "value": "EX-Sender", "role": "sender"}
    device = {"scheme": "example", "value": "EX-Device", "role": "device"}
    reading = {"name": "temperature_0_0", "value": 20.5, "unit": "°C"}
    cases = [
        ("ramses2", [other], {}, None),
        ("ramses2", [first, {**first, "value": "27c568"}], {}, None),
        ("ramses2", [first, {**first, "network": "EX-Other"}], {}, None),
        ("ramses2", [{**first, "scheme": "example"}], {}, None),
        ("ramses2", [{**first, "value": "EX-Invalid"}], {}, None),
        ("ramses2", [{**first, "value": "fffffe"}], {}, None),  # all devices
        ("ramses2", [first], {"passed": False}, None),
        ("ramses2", [first], {"protected": True}, None),
        ("example", [first], {}, None),
        ("ramses2", [sender, device, first], {}, None),
        ("ramses2", [sender, first], {}, "EX-Sender"),
        ("example", [device, first], {}, "EX-Device"),
        ("ramses2", [first, other], {"party": other}, "27c568"),
        ("ramses2", [first, other], {"party": {**other, "network": "EX-Other"}}, None),
    ]
    for i, (mode, parties, fields, _) in enumerate(cases):
        detail = reading | ({"party": fields["party"]} if "party" in fields else {})
        passed = fields.get("passed", True)
        assert isinstance(passed, bool)
        recording.heard(
            mode,
            i,
            passed,
            parties=parties,
            measurements=[detail],
            protected=fields.get("protected", False),
        )
    recording.add(
        "positions",
        "ramses2",
        len(cases),
        passed=True,
        check="example",
        latitude=0,
        longitude=0,
        parties=[first],
    )
    load(world, recording)
    assert world.pg.execute("""SELECT p.value FROM radio.measurement m
        LEFT JOIN radio.party p ON p.id=m.party_id ORDER BY m.t""").fetchall() == [
        (owner,) for *_, owner in cases
    ]
    assert world.pg.execute("SELECT party_id FROM radio.position").fetchall() == [(None,)]


def test_telemetry_from_saved_signal_and_call(world: World) -> None:
    recording = Recording(
        "call-and-signal", "EX-Receiver", datetime(2026, 3, 5, tzinfo=UTC), devices.TELEMETRY_HZ
    )
    recording.add("observations", "nav-ident", 12,
                  parties=[{"scheme": "nav-ident", "value": "EX-Nav", "role": "sender"}],
                  measurements=[{"name": "tone", "unit": "Hz", "value": 44}])  # fmt: skip
    for second, value, status in [(14, 89, "no audio"), (16, 90, "encrypted-skip")]:
        recording.add("calls", "nfm", second, status=status, seconds=1,
                      measurements=[{"name": "ctcss_hz", "unit": "Hz", "value": value}])  # fmt: skip
    load(world, recording)
    publish(world)
    client = world.browser()
    [nav] = ask(client, "devices", unit="Hz")["devices"]
    assert nav["device"]["id"] == "nav-ident::EX-Nav"
    [signal] = ask(client, "devices", device=nav["device"]["id"])["series"]
    assert [point["value"] for point in signal["points"]] == [44]
    [device] = read(client, "2026-03-05")["page"]["devices"]
    assert device["id"] == nav["device"]["id"]
    [series] = ask(
        client, "devices", tab="telemetry", protocol="nfm", freq_hz=str(devices.TELEMETRY_HZ)
    )["series"]
    assert [point["value"] for point in series["points"]] == [89]


def test_telemetry_bucket_includes_the_final_reading(world: World) -> None:
    recording = Recording(
        "bucket", "EX-Receiver", datetime(2026, 3, 5, tzinfo=UTC), devices.TELEMETRY_HZ
    )
    for value in range(241):
        recording.heard(
            "si443x", value, measurements=[{"name": "voltage", "unit": "V", "value": value}]
        )
    load(world, recording)
    client = world.browser()
    channel = {"tab": "telemetry", "protocol": "si443x", "freq_hz": str(devices.TELEMETRY_HZ)}
    [series] = ask(client, "devices", **channel)["series"]
    assert not series["points"]
    buckets = series["buckets"]
    assert sum(bucket["samples"] for bucket in buckets) == 241
    assert (buckets[0]["min"], buckets[-1]["max"]) == (0, 240)
    [zoomed] = ask(
        client, "devices", **channel, **{"from": buckets[-1]["t"], "to": buckets[-1]["until"]}
    )["series"]
    assert zoomed["points"][-1]["value"] == 240


def test_telemetry_deadline_suggests_a_shorter_range(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    load(world, devices.telemetry())
    client = world.browser()
    with world.pg.transaction(), monkeypatch.context() as patch:
        patch.setattr(device_api, "_TELEMETRY_SECONDS", 0.2, raising=False)
        world.pg.execute("LOCK TABLE radio.measurement IN ACCESS EXCLUSIVE MODE")
        reply = client.get("/api/v1/devices", params={"tab": "telemetry"})
        assert reply.status_code == 504
        assert (
            reply.json()["error"]["message"]
            == "Telemetry took too long. Choose a shorter date range."
        )
    assert ask(client, "devices", tab="telemetry", to="2026-03-05T00:00:20Z")["channels"]
