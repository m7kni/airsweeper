"""Invented reader output for Messages, loaded through the real writer and importer."""

from datetime import UTC, datetime
from pathlib import Path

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


def load_reports(pg: psycopg.Connection, folder: Path) -> None:
    """Include a tie across the report page boundary and failed and unchecked frames."""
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


THREAD_TEXTS = {
    "pocsag": ("Thread pager one", "Thread pager two", "Thread pager three", "Other pager"),
    "ermes": ("Ermes one", "Ermes two", "Ermes three", "Other ermes"),
    "tetra": ("Tetra one", "Tetra two", "Tetra three", "Other tetra"),
    "dmr-data": ("Dmr one", "Dmr two", "Dmr three", "Other dmr"),
    "meshtastic": ("Meshtastic one", "Meshtastic two", "Meshtastic three", "Other meshtastic"),
    "meshcore": ("Meshcore one", "Meshcore two", "Meshcore three", "Other meshcore"),
    "aprs": ("Aprs one", "Aprs two", "Aprs three", "Other aprs"),
}


def load_threads(pg: psycopg.Connection, folder: Path) -> tuple[str, dict[str, str]]:
    """Synthetic text threads for every addressed protocol, plus one outsider for each."""
    made = data.Recording(
        "example-threads", "EX-Receiver-5", datetime(2025, 10, 28, 13, tzinfo=UTC), data.PAGER
    )
    cases = [
        ("pocsag", 1, "pocsag", "receiver", "EX-T1", "EX-T2", {"function": 1, "speed": 1200}),
        ("ermes", 10, "ermes", "receiver", "EX-E1", "EX-E2", {"paging_area": "EX-1", "zone": "2"}),
        ("tetra", 20, "tetra-ssi", "receiver", "EX-TR1", "EX-TR2", {"pdu_type": "SDS"}),
        ("dmr-data", 30, "dmr-radio", "receiver", "EX-D2", "EX-D3",
         {"payload_state": "complete", "blocks": 3}),
        ("meshtastic", 40, "meshtastic", "receiver", "EX-M2", "EX-M3", {"hop_limit": 2}),
        ("meshcore", 50, "meshcore", "receiver", "EX-C2", "EX-C3", {"hop_limit": 1}),
        ("aprs", 60, "callsign", "sender", "EX-A1", "EX-A2", {"type": "UI"}),
    ]  # fmt: skip
    for protocol, start, scheme, role, recipient, outsider, meta in cases:
        texts = THREAD_TEXTS[protocol]
        for offset, text in enumerate(texts):
            if protocol == "aprs":
                parties = [
                    {"scheme": scheme, "role": role, "value": recipient if offset < 3 else outsider}
                ]
            else:
                sender = "EX-S1" if offset < 3 else "EX-S2"
                who = recipient if offset < 3 else outsider
                parties = [
                    {"scheme": scheme, "role": "sender", "value": sender},
                    {"scheme": scheme, "role": role, "value": who},
                ]
            made.heard(protocol, start + offset, decoded={
                "text": text, "type": protocol, **meta, "parties": parties,
            })  # fmt: skip
    path = folder / "threads.db"
    with listen_store.run(path, {}) as (db, run):
        listen_store.insert(db, run, data.AUDIO, made.rows, made.source)
    listen_search.sync(pg, path)
    recording = made.source["uid"][:32]
    rows = pg.execute(
        """SELECT d.text,e.event_key FROM event e JOIN recording r ON r.id=e.recording_id
        JOIN document d ON d.event_id=e.id WHERE r.uid=%s""",
        (recording,),
    )
    return recording, dict(rows.fetchall())


def load_pair_roles(pg: psycopg.Connection, folder: Path) -> tuple[str, dict[str, str]]:
    """A direct party pair in both directions, a third party, and a group with a message from it."""
    made = data.Recording(
        "example-roles", "EX-Receiver-6", datetime(2025, 10, 28, 14, tzinfo=UTC), data.PAGER
    )

    def dmr(role: str, value: str) -> dict[str, str]:
        return {"scheme": "dmr-radio", "role": role, "value": value}

    def tetra(role: str, value: str, scheme: str = "tetra-ssi") -> dict[str, str]:
        return {"scheme": scheme, "role": role, "value": value}

    for second, text, parties in [
        (1, "A to B", [dmr("sender", "EX-A"), dmr("receiver", "EX-B")]),
        (2, "B to A", [dmr("sender", "EX-B"), dmr("receiver", "EX-A")]),
        (3, "B to C", [dmr("sender", "EX-B"), dmr("receiver", "EX-C")]),
        (4, "C to B", [dmr("sender", "EX-C"), dmr("receiver", "EX-B")]),
        (5, "A to B again", [dmr("sender", "EX-A"), dmr("receiver", "EX-B")]),
    ]:
        made.heard(
            "dmr-data",
            second,
            decoded={
                "type": "UDT",
                "payload_state": "complete",
                "blocks": 1,
                "text": text,
                "parties": parties,
            },
        )
    group = tetra("group", "EX-G1", "tetra-group")
    for second, text, parties in [
        (10, "to group one", [tetra("sender", "EX-A"), group]),
        (11, "to group two", [tetra("sender", "EX-B"), group]),
        (12, "from group", [tetra("sender", "EX-G1", "tetra-group"), tetra("receiver", "EX-C")]),
    ]:
        made.heard("tetra", second, decoded={"pdu_type": "SDS", "text": text, "parties": parties})
    path = folder / "roles.db"
    with listen_store.run(path, {}) as (db, run):
        listen_store.insert(db, run, data.AUDIO, made.rows, made.source)
    listen_search.sync(pg, path)
    recording = made.source["uid"][:32]
    rows = pg.execute(
        """SELECT d.text,e.event_key FROM event e JOIN recording r ON r.id=e.recording_id
        JOIN document d ON d.event_id=e.id WHERE r.uid=%s""",
        (recording,),
    )
    return recording, dict(rows.fetchall())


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
