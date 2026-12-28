"""Invented reader output for Messages, loaded through the real writer and importer."""

import os
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import psycopg

from airsweeper import listen_search, listen_sondes, listen_store
from tests.viewer import data

ORIGINAL = "Bring the reed basket"
CORRECTED = "Bring the red basket"
PAGER = {
    "address": "EX-P01", "function": 1, "speed": 1200, "certainty": "checked", "corrected_bits": 2,
}  # fmt: skip
VARIANTS = {
    "address": "EX-P02", "function": 3, "speed": 2400, "certainty": "uncertain", "corrected_bits": 0,
}  # fmt: skip


def reports(made: data.Recording) -> None:
    """Add invented public frame metadata without message documents."""
    made.heard("acars", 15, decoded={"mode": "2", "label": "EX", "block_id": "3"})
    made.heard("vdl2", 16, decoded={"type": "AVLC"})
    made.heard("lora", 17, decoded={"type": "PHY frame", "factor": 8, "symbol_rate": 488.28125})
    made.heard("meshtastic", 18, decoded={"type": "PHY frame", "hop_limit": 2})
    [sonde] = listen_sondes.records(
        b'{"id":"EX-S","type":"RS41","frame":52,"temp":-4.5,"humidity":68}', "rs41"
    )
    made.heard("rs41", 19, decoded=sonde)


def report_snapshot(pg: psycopg.Connection, folder: Path) -> list[str]:
    """Give both services the same public metadata, including a tie across the page boundary."""
    from airsweeper.web import message_feed
    from tests import test_web_messages

    made = data.Recording("satellite-reports", "EX-T", datetime(2025, 1, 1, tzinfo=UTC), 400000000)
    for second, channel in [*((i, 0) for i in range(58)), (5, 1), (20, -1), (21, 2)]:
        made.add(
            "messages",
            "sat-telemetry",
            second,
            channel,
            decoder="packet-sat-telemetry",
            decoder_version="a" * 64,
            check="GEOSCAN CRC16",
            passed={55: False, 56: None}.get(second, True),
            decoded={"type": "geoscan", "octets": 32},
        )
    path = folder / "reports.db"
    with listen_store.run(path, {}, program="harvest") as (db, run):
        listen_store.insert(db, run, data.AUDIO, made.rows, made.source)
    listen_search.sync(pg, path)
    feed = folder / "snapshot.db"
    message_feed.local(path, feed)
    bounds = {
        "type": "sat-telemetry",
        "from": "2025-01-01T00:00:01",
        "to": "2025-01-01T00:00:57",
        "low": 400000000,
        "high": 400012500,
    }
    with (
        patch.dict(os.environ, AIRSWEEPER_MESSAGES=str(feed)),
        test_web_messages._client(folder) as client,
    ):
        items = client.get("/api/messages", params=bounds).json()["items"]
    assert len(items) == 50 and all(row["fields"] == {"octets": 32} for row in items)
    return [row["utc"] for row in items]


def load(pg: psycopg.Connection, folder: Path) -> tuple[str, dict[int, str]]:
    """Return the public recording and the key at each fixture offset in seconds."""
    made = data.Recording(
        "example-messages", "EX-Receiver-4", datetime(2025, 10, 28, 12, tzinfo=UTC), data.PAGER
    )
    for hz, snr in ((data.PAGER, 26), (data.PAGER + 200, 8)):
        made.heard(
            "pocsag", 1, False, frequency_hz=hz, snr_db=snr, decoded={**PAGER, "text": ORIGINAL}
        )
    for second, (name, value) in enumerate(VARIANTS.items(), 2):
        made.heard(
            "pocsag", second, None if second == 2 else True,
            decoded={**PAGER, name: value, "text": f"Example reading {second}"},
        )  # fmt: skip
    made.heard("pocsag", 7, decoded={**PAGER, "type": "tone"})
    made.heard("pocsag-512-batch", 8, decoded={"type": "batch", "speed": 512, "valid_words": 6})
    # A completed UDT text and an incomplete one. The latter's passed check covers its header.
    dmr = {
        "type": "UDT", "packet_format": 0, "udt_format": 4, "source": "EX-M04",
        "destination": "EX-M05", "group": False, "blocks": 3,
    }  # fmt: skip
    made.heard(
        "dmr-data", 9,
        decoded={**dmr, "payload_state": "complete", "blocks_received": 3, "text": "Windmill ready"},
    )  # fmt: skip
    made.heard("dmr-data", 10, decoded={**dmr, "payload_state": "incomplete", "blocks_received": 1})
    # Same header check and missing blocks, but one is position data and the other is a packet.
    made.heard("dmr-data", 11, decoded={**dmr, "udt_format": 5, "payload_state": "incomplete"})
    made.heard(
        "dmr-data", 12,
        decoded={**dmr, "type": "packet header", "packet_format": 3, "payload_state": "incomplete"},
    )  # fmt: skip
    made.heard("aprs", 13, decoded={"type": "UI", "text": "Invented packet comment"})
    made.heard("pocsag", 14, decoded={**PAGER, "text": "   "})
    reports(made)
    path = folder / "messages.db"
    with listen_store.run(path, {}) as (db, run):
        listen_store.insert(db, run, data.AUDIO, made.rows, made.source)
    listen_search.sync(pg, path)
    recording = made.source["uid"][:32]
    rows = pg.execute(
        """SELECT e.sample_start,e.event_key FROM event e JOIN recording r ON r.id=e.recording_id
        WHERE r.uid=%s AND e.freq_hz=%s""",
        (recording, data.PAGER),
    )
    return recording, {sample // data.RATE: key for sample, key in rows}


NOTE = "Check the weaker reading"


def correct(pg: psycopg.Connection, key: str) -> None:
    """Correct the stronger reading and leave a note on its copy."""
    pg.execute(
        """WITH chosen AS (INSERT INTO viewer.item(key,recording,kind,protocol,freq_hz,t,sample,alone,event)
            SELECT e.event_key,r.uid,e.kind::text,p.name,e.freq_hz,e.t,e.sample_start,true,e.id
            FROM event e JOIN recording r ON r.id=e.recording_id JOIN protocol p ON p.id=e.protocol_id
            WHERE (e.recording_id,e.t)=(SELECT recording_id,t FROM event WHERE event_key=%s)
            RETURNING id,key)
        INSERT INTO viewer.edit(item,kind,subject,source,value)
        SELECT id,'correction','text','owner',to_jsonb(%s::text) FROM chosen WHERE key=%s
        UNION ALL SELECT id,'note','','hand',to_jsonb(%s::text) FROM chosen WHERE key<>%s""",
        (key, CORRECTED, key, NOTE, key),
    )
