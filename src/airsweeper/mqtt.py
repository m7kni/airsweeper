"""Build and emit Home Assistant MQTT sensor snapshots through a caller's local sink."""

import json
import math
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass

_EXPORT_ID = re.compile(r"[a-z0-9_]{1,64}")


@dataclass(frozen=True, slots=True)
class SensorReading:
    """One numeric reading and its local permission labels.

    Use a stable, unique, operator-assigned export ID, not an on-air identifier.
    Use 1 to 64 lowercase ASCII letters, digits or underscores. Supply an ordinary
    sensor measurement, never a coordinate or received content. The operator name
    and tags are used only for matching and do not appear in messages.
    """

    export_id: str
    value: int | float
    operator_name: str | None = None
    tags: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class RFHealth:
    """Aggregate measurements, with no per-receiver labels. Omit missing values."""

    noise_floor_dbfs: float | None = None
    recordings_per_hour: float | None = None
    alert_count: int | None = None


def publish_sensors(
    publish: Callable[[str, str], None],
    *,
    enabled: bool = False,
    allowed_tags: frozenset[str] = frozenset(),
    allowed_names: frozenset[str] = frozenset(),
    readings: Iterable[SensorReading] = (),
    health: RFHealth | None = None,
) -> None:
    """Send discovery and numeric state to a local, non-retaining publish callback.

    Enabling exports supplied RF aggregates. Device readings also need an exact,
    case-sensitive match on a non-empty tag or operator name. This module neither
    opens a connection nor exports positions or received content. The caller must
    repeat the snapshot after Home Assistant restarts and supply subsequent updates.
    """
    if enabled is not True:
        return
    if allowed_tags or allowed_names:
        for reading in readings:
            named = reading.operator_name and reading.operator_name in allowed_names
            tagged = any(tag and tag in allowed_tags for tag in reading.tags)
            if (named or tagged) and _EXPORT_ID.fullmatch(reading.export_id):
                _sensor(
                    publish,
                    f"device_{reading.export_id}",
                    f"RF sensor {reading.export_id}",
                    reading.value,
                )
    if health is not None:
        _sensor(publish, "rf_noise_floor", "RF noise floor", health.noise_floor_dbfs, unit="dBFS")
        _sensor(
            publish,
            "rf_recordings_per_hour",
            "RF recordings per hour",
            health.recordings_per_hour,
            unit="recordings/h",
            non_negative=True,
        )
        if type(health.alert_count) is int:
            _sensor(
                publish, "rf_alert_count", "RF alert count", health.alert_count, non_negative=True
            )


def _sensor(
    publish: Callable[[str, str], None],
    key: str,
    name: str,
    value: float | None,
    *,
    unit: str | None = None,
    non_negative: bool = False,
) -> None:
    if type(value) is not int and (type(value) is not float or not math.isfinite(value)):
        return
    if non_negative and value < 0:
        return
    identity = f"airsweeper_{key}"
    state_topic = f"airsweeper/{key}/state"
    discovery = {"name": name, "unique_id": identity, "state_topic": state_topic}
    if unit is not None:
        discovery["unit_of_measurement"] = unit
    state = json.dumps(value, allow_nan=False)
    publish(f"homeassistant/sensor/{identity}/config", json.dumps(discovery))
    publish(state_topic, state)
