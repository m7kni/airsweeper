"""Invented trunked activity for the real importer, API and browser checks."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any

from psycopg import Connection

from airsweeper import listen_search, listen_store
from tests.viewer import data

START = datetime(2025, 1, 5, tzinfo=UTC)
END = START + timedelta(days=1)
GROUP = "dmr-group::EX-Group"
RADIO = "dmr-radio::EX-Handset"
PEER = "dmr-radio::EX-Peer"
GROUP_FIELDS: dict[str, Any] = {"talkgroup": "EX-Group", "source": "EX-Handset", "group": True}
FRAME_FIELDS = {"site": 6, "system": 72, "opcode": 3, "colour": 4, "service": "test service"}
HIDDEN = "Invented withheld content"


def recording(name: str, start: datetime = START) -> data.Recording:
    return data.Recording(name, "EX-Receiver", start, data.TRUNKED)


def fill(pg: Connection, folder: Path, *, replica: bool = False) -> None:
    made = recording("ex-trunked")
    for i in range(133):
        # Six frames with the same time cross page boundaries; their public keys differ.
        at = 60 + i // 6
        frame = ("channel grant", "registration", "control")[i % 3]
        made.heard("dmr", at, event_index=i, decoded={
            "type": frame, "slot": 1 + i % 2, **GROUP_FIELDS, **FRAME_FIELDS,
        })  # fmt: skip
    # Three other systems use one frequency each. DMR uses 68, including the busy one.
    for channel in range(1, 71):
        mode = {68: "nxdn-data", 69: "tetra", 70: "mpt"}.get(channel, "dmr")
        extra = {
            "dmr": {"colour": 8}, "nxdn-data": {"ran": 19},
            "tetra": {"mcc": 1, "mnc": 2, "location_area": 3, "colour_code": 7},
            "mpt": {"system": 27},
        }[mode]  # fmt: skip
        made.heard(mode, 15 + channel, channel=channel, decoded={"type": "other control", **extra})
    made.add("calls", "dmr", 210, slot=1, code="CC 4", seconds=3, status="ok", **GROUP_FIELDS)
    made.add("calls", "dmr", 290, slot=2, encrypted="yes", status="encrypted",
        text=HIDDEN, **GROUP_FIELDS)  # fmt: skip
    # The radio's status has no group. Only the Handsets timeline includes it.
    made.heard("dmr", 180, decoded={"type": "status", "service": "status", "source": "EX-Handset"})
    for at, source, destination in ((160, "EX-Handset", "EX-Peer"), (161, "EX-Peer", "EX-Handset")):
        made.heard("dmr", at, decoded={"type": "text", "text": "Invented example text",
            "source": source, "destination": destination, "group": False})  # fmt: skip
    made.heard("dmr", 162, decoded={"type": "text", "text": "Invented ambiguous text"}, parties=[
        {"scheme": "dmr-radio", "value": "EX-Handset", "role": "sender"},
        {"scheme": "dmr-radio", "value": "EX-Peer", "role": "sender"},
        {"scheme": "dmr-radio", "value": "EX-Third", "role": "receiver"},
    ])  # fmt: skip
    made.add("positions", "dmr-lrrp", 200, passed=True, check="example", latitude=0.1, longitude=0.1,
        decoded={"type": "fix", "source": "EX-Handset"})  # fmt: skip
    install(pg, folder, made, replica=replica)
    older = recording("ex-older-trunked", START - timedelta(days=9))
    older.heard("dmr", 12, decoded={"type": "old control", "slot": 1, **GROUP_FIELDS})
    install(pg, folder, older, replica=replica)


def install(pg: Connection, folder: Path, made: data.Recording, *, replica: bool = False) -> None:
    path = folder / f"{made.name}.db"
    with listen_store.run(path, {}) as (db, run):
        listen_store.insert(db, run, data.AUDIO, made.rows, made.source)
    if replica:
        digest = sha256(f"invented owner {made.name}".encode()).hexdigest()
        listen_search.sync(pg, path, owner=digest, part="events", digest=digest)
    else:
        listen_search.sync(pg, path)
    pg.execute("SET search_path=radio,public")
