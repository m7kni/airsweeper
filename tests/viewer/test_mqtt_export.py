"""A local broker receives a snapshot from the CLI and the real viewer tables."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from socket import socket

from airsweeper import cli, listen_sensors
from tests.viewer.data import SENSOR, Recording
from tests.viewer.test_edits import World, change, world
from tests.viewer.test_refresh import catch_up, load, remove

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def _broker(listener: socket) -> dict:
    received = {}
    with listener.accept()[0] as sock, sock.makefile("rb") as stream:
        sock.settimeout(5)
        assert stream.read(14) == b"\x10\x0c\x00\x04MQTT\x04\x02\x00\x3c\x00\x00"
        sock.sendall(b"\x20\x02\x00\x00")
        while (kind := stream.read(1)) != b"\xe0":
            assert kind == b"0"
            length = stream.read(1)[0]
            if length >= 128:
                length = length - 128 + 128 * stream.read(1)[0]
            body = stream.read(length)
            end = int.from_bytes(body[:2]) + 2
            received[body[2:end].decode()] = json.loads(body[end:])
        assert stream.read(1) == b"\x00"
    return received


def test_local_snapshot(world: World) -> None:
    recording = Recording("bench", "EX-Receiver", datetime.now(UTC) - timedelta(minutes=10), SENSOR)
    for i, device in enumerate(("EX-A", "EX-B", "EX-C"), 1):
        report = listen_sensors.typed({"model": "example", "id": device, "temperature_C": i + 10})
        recording.heard(
            "sensor-rtl433",
            i,
            parties=report["parties"],
            measurements=report["measurements"]
            if i != 2
            else [{"name": "temperature", "unit": "C", "value": i + 10}],
        )
    for second, name, role, value in (
        (4, "EX-Mixed", "device", 14),
        (5, "EX-Mixed", "sender", 90),
        (6, "EX-Sender", "sender", 91),
    ):
        recording.heard("enocean", second, parties=[{"scheme": "enocean", "value": name, "role": role}],
                        measurements=[{"name": "temperature", "unit": "C", "value": value}])  # fmt: skip
    load(world, recording)
    catch_up(world)
    client = world.browser()
    change(client, "name", "Workbench", subject="rtl433%2Fexample::EX-A")
    change(client, "name", "Mixed", subject="enocean::EX-Mixed")
    change(client, "name", "Sender", subject="enocean::EX-Sender")
    [(key,)] = world.pg.execute(
        "SELECT event_key FROM radio.event ORDER BY t LIMIT 1 OFFSET 1"
    ).fetchall()
    change(client, "tag", True, key, tag="ha-export")
    world.pg.execute("""INSERT INTO radio.channel_level(recording_id,freq_hz,width_hz,first_s,last_s,noise,mean,peak)
        SELECT id,100000,1000,'{0}','{1}','{0.001}','{1}','{1}' FROM radio.recording""")
    args = ["viewer", "mqtt", "--config", str(world.config)]
    assert cli.main(args) != cli.OK
    with socket() as listener, ThreadPoolExecutor(1) as pool:
        listener.bind(("127.0.0.1", 0))
        listener.settimeout(6)
        listener.listen()
        with world.config.open("a") as file:
            file.write(f"""mqtt_host='127.0.0.1'
mqtt_port={listener.getsockname()[1]}
mqtt_names=['Workbench', 'Mixed', 'Sender']
mqtt_tags=['ha-export']
""")
        received = pool.submit(_broker, listener)
        assert cli.main(args) == cli.OK
        messages = received.result()
    assert messages["airsweeper/rf_recordings_per_hour/state"] == 1
    assert messages["airsweeper/rf_alert_count/state"] == 0
    assert round(messages["airsweeper/rf_noise_floor/state"]) == -30
    assert sorted(v for k, v in messages.items() if k.startswith("airsweeper/device_")) == [
        11,
        12,
        14,
    ]
    assert len(messages) == 12 and "EX-" not in str(messages)


def test_snapshot_withholds_replaced_device_receipts(world: World) -> None:
    recording = Recording(
        "replace", "EX-Receiver", datetime.now(UTC) - timedelta(minutes=5), SENSOR
    )
    report = listen_sensors.typed({"model": "example", "id": "EX-A", "temperature_C": 17})
    recording.heard(
        "sensor-rtl433", 1, parties=report["parties"], measurements=report["measurements"]
    )
    load(world, recording)
    catch_up(world)
    change(world.browser(), "name", "Bench", subject="rtl433%2Fexample::EX-A")
    with socket() as listener, ThreadPoolExecutor(1) as pool:
        listener.bind(("127.0.0.1", 0))
        listener.settimeout(6)
        listener.listen()
        with world.config.open("a") as file:
            file.write(
                f"mqtt_host='127.0.0.1'\nmqtt_port={listener.getsockname()[1]}\nmqtt_names=['Bench']\n"
            )

        def devices() -> list:
            received = pool.submit(_broker, listener)
            assert cli.main(["viewer", "mqtt", "--config", str(world.config)]) == cli.OK
            messages = received.result()
            assert messages["airsweeper/rf_alert_count/state"] == 0
            return [
                value
                for topic, value in messages.items()
                if "/device_" in topic or "/airsweeper_device_" in topic
            ]

        discovery, value = devices()
        assert value == 17 and discovery["state_topic"].startswith("airsweeper/device_")
        row = recording.rows[0][1]
        row["protected"] = True
        load(world, recording, "2")
        assert not devices(), "replaced receipt reached MQTT before the device refresh"
        catch_up(world)
        assert not devices()
        row.pop("protected")
        row["measurements"][0]["value"] = 19
        load(world, recording, "3")
        assert not devices()
        catch_up(world)
        assert devices() == [discovery, 19]
        remove(world, recording.name)
        assert not devices()
