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
