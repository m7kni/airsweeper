"""Publish one local snapshot, using MQTT 3.1.1 clean sessions and non-retained QoS 0."""

import socket
from collections.abc import Iterator

import psycopg

from airsweeper.config import ConfigError, Viewer
from airsweeper.mqtt import RFHealth, SensorReading, publish_sensors
from airsweeper.viewer.ids import Identity
from airsweeper.viewer.settings import Settings
from airsweeper.viewer.webhook import local_endpoint

# No arbitrary measurement names or fields, in particular no position components.
_METRICS = {
    ("temperature", "C"): "temperature_c",
    ("temperature_C", "C"): "temperature_c",
    ("temperature_C", "°C"): "temperature_c",
    ("humidity", "%"): "humidity_pct",
    ("pressure_hPa", "hPa"): "pressure_hpa",
}


def _readings(conn: psycopg.Connection, raw: Viewer) -> Iterator[SensorReading]:
    names = {
        Identity.parse(key): name
        for key, name in conn.execute(
            "SELECT identity,name FROM viewer.name WHERE name=ANY(%s)", (list(raw.mqtt_names),)
        )
    }
    # A tag on an ambiguous reception does not authorise all the parties in it.
    tagged = {
        Identity(scheme, value): frozenset(tags)
        for scheme, value, tags in conn.execute(
            """SELECT p.scheme,p.value,array_agg(DISTINCT i.name) FROM viewer.item_tag i
        JOIN radio.recording r ON r.uid=i.recording
        JOIN radio.event e ON e.recording_id=r.id AND e.event_key=i.key
        JOIN radio.event_party x ON x.event_id=e.id AND x.role='device'
        JOIN radio.party p ON p.id=x.party_id
        WHERE i.source='hand' AND i.name=ANY(%s) AND NOT EXISTS (
            SELECT FROM radio.event_party y WHERE y.event_id=e.id AND y.role='device' AND y.party_id<>p.id)
        GROUP BY p.scheme,p.value""",
            (list(raw.mqtt_tags),),
        )
    }
    for identity in names.keys() | tagged.keys():
        if identity.network:
            continue
        seen = set()
        for party, name, unit, value in conn.execute(
            """SELECT p.id,d.name,d.unit,d.value FROM viewer_derived.device_total d
            JOIN radio.party p ON (p.scheme,p.value)=(d.scheme,d.device)
            WHERE d.measured AND d.checked='passed' AND NOT d.encrypted AND NOT d.incomplete
                AND (d.scheme,d.device)=(%s,%s)
            ORDER BY d.t DESC,d.key DESC,d.name""",
            (identity.scheme, identity.value),
        ):
            metric = _METRICS.get((name, unit))
            if metric and metric not in seen:
                seen.add(metric)
                yield SensorReading(
                    f"{party}_{metric}",
                    value,
                    names.get(identity),
                    tagged.get(identity, frozenset()),
                )


def _health(conn: psycopg.Connection) -> RFHealth:
    [(floor, count, unread)] = conn.execute("""WITH recent AS (
        SELECT id FROM radio.recording WHERE start BETWEEN now()-interval '1 hour' AND now())
        SELECT (SELECT 10*log(avg(n)::float8) FROM recent r JOIN radio.channel_level l ON l.recording_id=r.id
            CROSS JOIN LATERAL unnest(l.noise) n WHERE n>0), (SELECT count(*) FROM recent),
            (SELECT count(*) FROM viewer.follow WHERE alert_on AND unread IS NOT NULL)""").fetchall()
    return RFHealth(floor, count, unread)


def _publish(sock: socket.socket, topic: str, payload: str) -> None:
    key = topic.encode()
    data = len(key).to_bytes(2) + key + payload.encode()
    size = len(data)
    header = bytearray(b"\x30")
    while size >= 128:
        header.append(128 | (size % 128))
        size //= 128
    header.append(size)
    sock.sendall(header + data)


def snapshot(settings: Settings, raw: Viewer) -> None:
    """Publish only on explicit invocation. Close the database before opening the socket."""
    if not raw.mqtt_host:
        raise ConfigError("Set viewer.mqtt_host to enable a local MQTT snapshot.")
    endpoint = local_endpoint(raw.mqtt_host, raw.mqtt_port)
    try:
        with psycopg.connect(settings.read_dsn, connect_timeout=5) as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            health = _health(conn)
            readings = list(_readings(conn, raw)) if raw.mqtt_names or raw.mqtt_tags else []
    except psycopg.Error as error:
        raise ValueError(
            "Cannot read the viewer snapshot. Check the database and migrations."
        ) from error
    with socket.create_connection(endpoint, timeout=5) as sock:
        # MQTT 3.1.1 CONNECT: clean session, anonymous, broker-assigned client ID.
        sock.sendall(b"\x10\x0c\x00\x04MQTT\x04\x02\x00\x3c\x00\x00")
        with sock.makefile("rb") as reply:
            if reply.read(4) != b"\x20\x02\x00\x00":
                raise OSError("The local MQTT broker refused the connection.")
            publish_sensors(
                lambda topic, payload: _publish(sock, topic, payload),
                enabled=True,
                allowed_names=frozenset(raw.mqtt_names),
                allowed_tags=frozenset(raw.mqtt_tags),
                health=health,
                readings=readings,
            )
            sock.sendall(b"\xe0\x00")
