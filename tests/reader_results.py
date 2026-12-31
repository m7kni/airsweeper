"""Invented SQLite reader results for tests of the dedicated replica."""

import json
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from tempfile import mkdtemp

from airsweeper import listen_store
from airsweeper.listen_replace import replace_sources


@dataclass(frozen=True)
class Reading:
    event_key: str
    protocol: str
    kind: str
    utc: str
    frequency_hz: int
    columns: dict
    fields: dict


def write_result(path: Path, recording: dict, reader: str, rows: Iterable[Reading], version="1"):
    """Seed source rows with prescribed event keys, including conflicts across sources."""
    with listen_store.run(path, {}, program="fixture") as (db, run):
        db.execute(
            "INSERT INTO recordings(id,path,radio,centre_hz,rate,start,seconds) VALUES(1,?,?,?,?,?,?)",
            (
                recording["path"],
                *(recording.get(k) for k in ("radio", "hz", "fs", "start", "seconds")),
            ),
        )
        db.execute(
            "INSERT INTO recording_identity VALUES(?,1,?)", (recording["uid"], recording["path"])
        )
        for row in rows:
            body = row.columns
            common = (row.event_key, run, 1, row.utc, row.frequency_hz, row.protocol)
            fields = json.dumps(row.fields | {"decoder": reader, "decoder_version": version})
            if row.kind == "call":
                db.execute(
                    """INSERT INTO calls(event_key,run,recording,utc,frequency_hz,protocol,
                    encrypted,status,mp3,seconds,slot,fields) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        *common,
                        body.get("encrypted", 0),
                        *(body.get(k) for k in ("status", "mp3", "seconds", "slot")),
                        fields,
                    ),
                )
                # The real SQLite trigger records the call's observed encryption and availability.
            else:
                assert row.kind in ("frame", "message") and bool(body.get("text")) == (
                    row.kind == "message"
                )
                db.execute(
                    """INSERT INTO messages(event_key,run,recording,utc,frequency_hz,protocol,
                    encrypted,passed,text,fields,decoder,version) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        *common,
                        body.get("encrypted", 0),
                        body.get("passed"),
                        body.get("text"),
                        fields,
                        reader,
                        version,
                    ),
                )
    return path


def publisher(pg, root: Path):
    """Publish invented winners through the same entry point as harvest."""

    def publish(owner, reader, rows, *, recording=None, version="1"):
        if recording is None:
            recording = {
                "path": owner,
                "uid": listen_store._key("recording", owner),
                "start": "2025-01-01T00:00:00Z",
            }
        # Each write is a new result, even when its rows and version did not change.
        folder = Path(mkdtemp(dir=root))
        path = write_result(folder / "result.db", recording, reader, rows, version)
        replace_sources(pg, owner, folder.name, [(path, 1, [reader], folder)], {reader}, {})
        return folder

    return publish
