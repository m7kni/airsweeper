"""Exercise the opt-in MQTT publisher with an in-memory broker."""

import json

from airsweeper.mqtt import RFHealth, SensorReading, publish_sensors


class Broker:
    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []

    def publish(self, topic: str, payload: str) -> None:
        self.messages.append((topic, payload))


def test_discovery_and_state_go_only_to_approved_sensors_and_rf_aggregates() -> None:
    broker = Broker()
    publish_sensors(
        broker.publish,
        enabled=True,
        allowed_tags=frozenset({"ha-export"}),
        allowed_names=frozenset({"Invented workbench"}),
        readings=[
            SensorReading("bench_a", 12.5, tags=frozenset({"ha-export"})),
            SensorReading("bench_b", 0, operator_name="Invented workbench"),
            SensorReading("other_a", 30, tags=frozenset({"ha-export-other"})),
            SensorReading("other_b", 40, operator_name="Invented workbench spare"),
            SensorReading("other_c", 50, operator_name="invented workbench"),
            SensorReading("unlabelled", 60),
        ],
        health=RFHealth(noise_floor_dbfs=-74.5, recordings_per_hour=13.5, alert_count=2),
    )

    expected = {
        "device_bench_a": (12.5, None),
        "device_bench_b": (0, None),
        "rf_noise_floor": (-74.5, "dBFS"),
        "rf_recordings_per_hour": (13.5, "recordings/h"),
        "rf_alert_count": (2, None),
    }
    messages = {topic: json.loads(payload) for topic, payload in broker.messages}
    expected_topics = {f"homeassistant/sensor/airsweeper_{key}/config" for key in expected} | {
        f"airsweeper/{key}/state" for key in expected
    }
    assert messages.keys() == expected_topics
    assert len(broker.messages) == len(expected_topics)
    for key, (value, unit) in expected.items():
        discovery = messages[f"homeassistant/sensor/airsweeper_{key}/config"]
        assert discovery["unique_id"] == f"airsweeper_{key}"
        assert discovery["state_topic"] == f"airsweeper/{key}/state"
        assert messages[discovery["state_topic"]] == value
        assert discovery.keys() == {"name", "unique_id", "state_topic"} | (
            {"unit_of_measurement"} if unit is not None else set()
        )
        assert discovery.get("unit_of_measurement") == unit
    assert all("Invented workbench" not in payload for _, payload in broker.messages)
    assert all("ha-export" not in payload for _, payload in broker.messages)


def test_disabled_by_default_even_with_permissions_and_health() -> None:
    broker = Broker()
    publish_sensors(
        broker.publish,
        allowed_names=frozenset({"Invented workbench"}),
        readings=[SensorReading("bench", 20, operator_name="Invented workbench")],
        health=RFHealth(alert_count=1),
    )
    assert broker.messages == []


def test_enabling_aggregates_does_not_implicitly_allow_devices() -> None:
    broker = Broker()
    publish_sensors(
        broker.publish,
        enabled=True,
        readings=[SensorReading("bench", 20, tags=frozenset({"ha-export"}))],
        health=RFHealth(alert_count=0),
    )
    assert {topic for topic, _ in broker.messages} == {
        "homeassistant/sensor/airsweeper_rf_alert_count/config",
        "airsweeper/rf_alert_count/state",
    }
    assert dict(broker.messages)["airsweeper/rf_alert_count/state"] == "0"


def test_invalid_aliases_readings_and_permissions_emit_nothing() -> None:
    broker = Broker()
    publish_sensors(
        broker.publish,
        enabled=True,
        allowed_tags=frozenset({"ha-export", "*", ""}),
        allowed_names=frozenset({""}),
        readings=[
            SensorReading("bad/+/alias", 12, tags=frozenset({"ha-export"})),
            SensorReading("invalid_value", float("inf"), tags=frozenset({"ha-export"})),
            SensorReading("other", 20, tags=frozenset({"unapproved"})),
            SensorReading("empty_labels", 25, operator_name="", tags=frozenset({""})),
        ],
        health=RFHealth(noise_floor_dbfs=float("nan"), recordings_per_hour=-1, alert_count=-1),
    )
    assert broker.messages == []
