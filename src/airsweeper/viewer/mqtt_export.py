"""Publish one local snapshot, using MQTT 3.1.1 clean sessions and non-retained QoS 0."""

import asyncio
import socket
from collections.abc import AsyncIterator

import psycopg

from airsweeper.config import ConfigError, Viewer
from airsweeper.mqtt import RFHealth, SensorReading, publish_sensors
from airsweeper.viewer import refresh
from airsweeper.viewer.db import Database
from airsweeper.viewer.edits import store
from airsweeper.viewer.ids import Identity
from airsweeper.viewer.refresh import devices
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


async def _readings(conn: psycopg.AsyncConnection, raw: Viewer) -> AsyncIterator[SensorReading]:
    names = {
        Identity.parse(key): name
        async for key, name in await conn.execute(
            "SELECT identity,name FROM viewer.name WHERE name=ANY(%s)", (list(raw.mqtt_names),)
        )
    }
    # A tag on an ambiguous reception does not authorise all the parties in it.
    tagged = {
        Identity(scheme, value): frozenset(tags)
        async for scheme, value, tags in await conn.execute(
            f"""SELECT p.scheme,p.value,array_agg(DISTINCT i.name) FROM viewer.item_tag i
        JOIN radio.recording r ON r.uid=i.recording
        JOIN {store.KEYED_EVENT.format(w="i")}
        JOIN radio.event_party x ON x.event_id=e.id AND x.role='device'
        JOIN radio.party p ON p.id=x.party_id
        WHERE i.source='hand' AND i.name=ANY(%s) AND NOT EXISTS (
            SELECT FROM radio.event_party y WHERE y.event_id=e.id AND y.role='device' AND y.party_id<>p.id)
        GROUP BY p.scheme,p.value""",
            (list(raw.mqtt_tags),),
        )
    }
    allowed = [key for key in names.keys() | tagged.keys() if not key.network]
    if not allowed:
        return
    # A replacement can change disclosure flags before the worker has rebuilt its counts.
    # Join the successful device receipt to the authoritative load in the same snapshot as
    # the grants and values. Never use an orphan, a pending refresh or a failed attempt.
    # Devices also includes some sender and recipient roles, which the export has
    # never included. Recount only recordings where such a reading won the cache.
    rows = await conn.execute(
        f"""WITH cached AS MATERIALIZED (
            SELECT p.id,p.scheme,p.value AS device,d.recording,d.name,d.unit,d.value,d.t,d.key,d.checked,
                EXISTS (SELECT FROM radio.event_party x JOIN radio.party q ON q.id=x.party_id
                    JOIN radio.measurement m ON m.event_id=x.event_id AND m.party_id=x.party_id
                    WHERE x.event_id=e.id AND x.role='device' AND (q.scheme,q.value)=(p.scheme,p.value)
                    AND m.name=d.name AND m.unit IS NOT DISTINCT FROM d.unit) AS legacy
            FROM unnest(%(schemes)s::text[],%(values)s::text[]) a(scheme,device)
            JOIN radio.party p ON (p.scheme,p.value)=(a.scheme,a.device)
            JOIN viewer_derived.device_total d ON (d.scheme,d.device)=(a.scheme,a.device)
            JOIN viewer_derived.loaded l ON l.recording=d.recording AND l.step=%(step)s
            JOIN ({await refresh._stamps(conn)}) s ON s.recording=d.recording AND s.stamp=l.stamp
            JOIN radio.recording r ON r.uid=d.recording JOIN {store.KEYED_EVENT.format(w="d")}
            WHERE l.failed IS NULL AND d.measured AND NOT d.encrypted AND NOT d.incomplete
            AND d.name=ANY(%(names)s)
        ), recount AS MATERIALIZED (SELECT DISTINCT recording FROM cached WHERE NOT legacy),
        readings AS (
            SELECT id,scheme,device,name,unit,value,t,key,checked FROM cached
            WHERE recording NOT IN (SELECT recording FROM recount)
            UNION ALL
            SELECT p.id,p.scheme,p.device,d.name,d.unit,d.value,d.t,d.key,d.checked
            FROM recount changed CROSS JOIN LATERAL ({devices.for_recording("changed.recording", legacy=True)}) d
            JOIN (SELECT DISTINCT recording,id,scheme,device FROM cached) p
                ON (p.recording,p.scheme,p.device)=(d.recording,d.scheme,d.device)
            WHERE d.measured AND NOT d.encrypted AND NOT d.incomplete
        ) SELECT id,scheme,device,name,unit,value FROM readings WHERE checked='passed'
        ORDER BY t DESC,key DESC,name""".encode(),
        {
            "schemes": [key.scheme for key in allowed],
            "values": [key.value for key in allowed],
            "step": devices.STEP,
            "meter_types": list(devices.METERS),
            "names": sorted({name for name, _ in _METRICS}),
        },
    )
    seen = set()
    async for party, scheme, device, name, unit, value in rows:
        metric = _METRICS.get((name, unit))
        if metric and (party, metric) not in seen:
            seen.add((party, metric))
            identity = Identity(scheme, device)
            yield SensorReading(
                f"{party}_{metric}",
                value,
                names.get(identity),
                tagged.get(identity, frozenset()),
            )


async def _health(conn: psycopg.AsyncConnection) -> RFHealth:
    rows = await conn.execute("""WITH recent AS (
        SELECT id FROM radio.recording WHERE start BETWEEN now()-interval '1 hour' AND now())
        SELECT (SELECT 10*log(avg(n)::float8) FROM recent r JOIN radio.channel_level l ON l.recording_id=r.id
            CROSS JOIN LATERAL unnest(l.noise) n WHERE n>0), (SELECT count(*) FROM recent),
            (SELECT count(*) FROM viewer.follow WHERE alert_on AND unread IS NOT NULL)""")
    [(floor, count, unread)] = await rows.fetchall()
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


async def _snapshot(settings: Settings, raw: Viewer) -> tuple[RFHealth, list[SensorReading]]:
    db = Database(settings.read_dsn)
    try:
        await db.open()
        async with db.read() as conn:
            health = await _health(conn)
            readings = (
                [row async for row in _readings(conn, raw)]
                if raw.mqtt_names or raw.mqtt_tags
                else []
            )
            return health, readings
    except psycopg.Error as error:
        raise ValueError(
            "Cannot read the viewer snapshot. Check the database and migrations."
        ) from error
    finally:
        await db.close()


def snapshot(settings: Settings, raw: Viewer) -> None:
    """Read only once the broker is ready. Never hold the transaction over a network write."""
    if not raw.mqtt_host:
        raise ConfigError("Set viewer.mqtt_host to enable a local MQTT snapshot.")
    endpoint = local_endpoint(raw.mqtt_host, raw.mqtt_port)
    with socket.create_connection(endpoint, timeout=5) as sock:
        # MQTT 3.1.1 CONNECT: clean session, anonymous, broker-assigned client ID.
        sock.sendall(b"\x10\x0c\x00\x04MQTT\x04\x02\x00\x3c\x00\x00")
        with sock.makefile("rb") as reply:
            if reply.read(4) != b"\x20\x02\x00\x00":
                raise OSError("The local MQTT broker refused the connection.")
            health, readings = asyncio.run(_snapshot(settings, raw))
            publish_sensors(
                lambda topic, payload: _publish(sock, topic, payload),
                enabled=True,
                allowed_names=frozenset(raw.mqtt_names),
                allowed_tags=frozenset(raw.mqtt_tags),
                health=health,
                readings=readings,
            )
            sock.sendall(b"\xe0\x00")
