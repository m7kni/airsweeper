"""Every stored column is in the details of an item exactly once, or is listed here with a reason."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

from tests.viewer import data
from tests.viewer.test_edits import World, world
from tests.viewer.test_refresh import load

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]

NUMBER = "a row number, which changes on a reload"
SAME_TIME = "a copy of the item's time"
INDEX = "for the search index"
# A new column or table fails the test until it is shown, or is added here on purpose.
INTERNAL = {
    "event.id": NUMBER,
    "event.uid": "the first half of the key",
    "event.xmin": "the PostgreSQL row version, not part of the report",
    "event.ctid": "the PostgreSQL row location, not part of the report",
    "event.event_key_bytes": "the binary form of the item's address",
    "party.network": "the scope of an identity, also kept in reader fields",
    "recording.receiver_profile_id": NUMBER,
    "recording.capture_pass_key": "a private reference to a capture run",
    "recording.visit": "the recording's place within a capture run",
    "recording.part": "the recording's place within a visit",
    "recording.dropped": "sample loss for the whole recording",
    "recording.span": "computed from start and duration",
    "event.recording_id": NUMBER,
    "event.protocol_id": NUMBER,
    "event.decoder_id": NUMBER,
    "protocol.id": NUMBER,
    "protocol.family": "the importer repeats the name here",
    "decoder.id": NUMBER,
    "recording.id": NUMBER,
    "recording.path": "a stored place",
    "document.event_id": NUMBER,
    "document.id": NUMBER,
    "document.t": INDEX,
    "document.freq_hz": INDEX,
    "document.protocol_id": INDEX,
    "document.text_hash": INDEX,
    "party.id": NUMBER,
    "party.first_t": "about the identity, not the item",
    "party.last_t": "about the identity, not the item",
    "event_party.event_id": NUMBER,
    "event_party.party_id": NUMBER,
    "event_party.t": SAME_TIME,
    "call.event_id": NUMBER,
    "call.mp3": "a stored place; the audio has a state",
    "call.observed_encrypted": "reader observation for grouping, not the published event state",
    "call.observed_available": "original availability, not current audio access",
    "call.restricted": "grouping decision, not an additional public status",
    "call.historical_reason": "import provenance used by the historical filter",
    "position.event_id": NUMBER,
    "position.party_id": "the identities are listed by themselves",
    "position.t": SAME_TIME,
    "measurement.event_id": NUMBER,
    "measurement.party_id": NUMBER,
    "measurement.t": SAME_TIME,
    "signal_group.id": NUMBER,
    "signal_shape.event_id": NUMBER,
    "signal_shape.group_id": NUMBER,
    "import_run.source": "a digest of a stored place",
    "transcript.event_key": "the key of the item",
    "transcript.segments": "times for the player",
    "transcript.score": "each model has its own scale",
    "transcript.attempts": "work of the transcriber",
    "transcript.priority": "an order, not a judgement",
    "transcript.settings": "work of the transcriber",
    "transcript.run_started": "work of the transcriber",
    "transcript.loaded": "work of the transcriber",
    "transcript.source": "a stored place",
    "transcript.digest": "work of the transcriber",
}
# Migration 0088 installs these at startup rather than at the first regroup.
# The first group describes a conversation or repeats the event, not an item field.
# The second group tracks work to do and does not describe a reception.
GROUPING = {
    "conversations": "id version reason uncertain start_utc end_utc protocol_id",
    "conversation_members": "conversation ordinal call copy_of speaker gap_seconds",
    "conversation_parts": (
        "id version start_utc end_utc reason uncertain ordinal call copy_of speaker "
        "gap_seconds t seconds freq_hz mp3"
    ),
    "conversation_limits": "mode seconds",
    "conversation_gaps": "mode reason half_seconds total",
    "dirty_recording": "recording revision words calls",
    "regroup": "recording_id",
    "conversation_build": "one version limits",
    "conversation_window": "protocol_id first_t last_t recordings counts gaps",
    "model_change": "one revision",
    "first_words": "document_id arrival",
    "dirty_day": "day revision",
}
# Tables and views that say nothing about one item, or that repeat what other tables hold.
OTHER = {
    *GROUPING,
    "archived_fact", "archived_month", "frame", "hot_event",
    # Conversation-only labels and acoustic data must never enter the general item document.
    "voice_policy", "voice_profile", "voice_turn", "voice_source", "voice_forgotten",
    "activity_hour", "batch", "budget", "burst", "burst_activity", "call_transcript",
    "channel_level", "embedding", "embedding_control", "embedding_model", "embedding_send", "harvest_control", "harvest_job",
    "harvest_source", "harvest_transcript", "import_source", "metadata_range", "modulation", "reading", "reading_minute",
    "capture_gap", "capture_pass", "encrypted_copy", "harvest_plan", "harvest_scan", "harvest_pass", "media_asset", "receiver_profile",
    "migration", "recording_activity", "search_version", "transcript_model",
}  # fmt: skip
WORDS = {"event.kind": "call", "event.checked": "passed", "event.encrypted": False}


def _columns(pg: Any) -> dict[str, str]:
    return dict(
        pg.execute(
            """SELECT c.table_name||'.'||c.column_name,c.udt_name FROM information_schema.columns c
            WHERE c.table_schema='radio' ORDER BY 1"""
        ).fetchall()
    )


def _values(value: Any) -> Iterator[Any]:
    if isinstance(value, dict | list):
        for one in value.values() if isinstance(value, dict) else value:
            yield from _values(one)
    else:
        yield value


def _marks(columns: dict[str, str]) -> dict[str, Any]:
    """A value for each column that no other column has."""
    made: dict[str, Any] = {}
    for number, (name, kind) in enumerate(columns.items(), 101):
        if name.split(".")[0] in OTHER or name in INTERNAL or name in WORDS:
            continue
        if kind in ("int2", "int4", "int8"):
            made[name] = number
        elif kind in ("float4", "float8"):
            made[name] = number + 0.5
        elif kind == "timestamptz":
            made[name] = datetime(2025, 1, 1, tzinfo=UTC) + timedelta(days=number)
        else:
            made[name] = f"mark of {name}"
    return made


def test_every_column_is_shown_once_or_internal(world: World) -> None:
    pg = world.pg
    columns = _columns(pg)
    tables = {name.split(".")[0] for name in columns}
    assert {*INTERNAL, *WORDS} <= columns.keys() and tables >= OTHER, "listed and not there"

    # The event view owns field coverage across the three physical stores.
    def fields(table: str) -> set[str]:
        return {name.split(".")[1] for name in columns if name.startswith(table + ".")}

    for table, names in GROUPING.items():
        assert fields(table) == set(names.split()), table
    event_fields = fields("event") - {"xmin", "ctid"}
    assert fields("hot_event") == fields("archived_fact") == event_fields
    # The frame reader also projects these fields from the stored JSON for indexing.
    assert fields("frame") == event_fields | {
        "slot",
        "colour",
        "opcode",
        "manufacturer",
        "grant",
        "service",
    }
    assert fields("archived_month") == {"first_day", "manifest_sha256", "detached_at"}
    recording = data.Recording("one", "EX-1", datetime(2025, 1, 1, tzinfo=UTC), 100_000_000)
    recording.add("calls", "dmr", 1, status="ok", seconds=1)
    load(world, recording)
    marks = _marks(columns)
    special = {
        "event.raw": "ab" * 9,
        "signal_shape.evidence": "structured",  # one of a fixed list
        "event.event_key": "cd" * 32,
        "recording.uid": "ef" * 16,
        "position.geog": 12.25,
        "document.part": "message",
        "transcript.state": "done",
    }
    marks |= special
    pg.execute("SET search_path=radio,public")
    [(event, group)] = pg.execute(
        """WITH g AS (INSERT INTO signal_group(label) VALUES('x') RETURNING id)
        SELECT e.id,g.id FROM event e,g"""
    ).fetchall()
    pg.execute("DELETE FROM document; DELETE FROM import_run")
    pg.execute(
        """INSERT INTO party(scheme,value) VALUES('x','x');
        INSERT INTO event_party(event_id,party_id,role,t) SELECT e.id,p.id,'x',e.t FROM event e,party p;
        INSERT INTO position(event_id,t,geog,format)
            SELECT id,t,ST_SetSRID(ST_MakePoint(-12.75,12.25),4326)::geography,'x' FROM event;
        INSERT INTO measurement(event_id,t,name,value) SELECT id,t,'x',1 FROM event;
        INSERT INTO document(event_id,part,t,freq_hz,text,text_hash)
            SELECT id,'message',t,freq_hz,'x',uid FROM event;
        INSERT INTO import_run SELECT source,1,'{}' FROM harvest_source"""
    )
    pg.execute("INSERT INTO signal_shape(event_id,group_id) VALUES(%s,%s)", (event, group))
    pg.execute(
        "UPDATE event SET event_key_bytes=decode(%s,'hex'),uid=%s",
        (special["event.event_key"], "cd" * 16),
    )
    pg.execute(
        """INSERT INTO transcript(event_key,model,version,state,text,attempts,priority,settings,
            run_started,source,digest) VALUES(%s,'x','x','done','x',1,1,'{}',now(),'x','x')""",
        (special["event.event_key"],),
    )
    pg.execute("DELETE FROM document WHERE part='transcript'")
    left = []
    for name, mark in marks.items():
        table, column = name.split(".")
        if name in special and name not in ("event.raw", "recording.uid", "signal_shape.evidence"):
            continue
        if name == "event.raw":
            mark = bytes.fromhex(mark)
        elif name == "transcript.failure":
            left.append(name)  # only a transcript without text has one
            continue
        elif columns[name] == "jsonb":
            key = "program" if name == "import_run.details" else "mark"
            pg.execute(
                f"UPDATE {table} SET {column}=jsonb_build_object(%s::text,%s::text)", (key, mark)
            )
            continue
        # The importer keeps other calls away from this one, so every row is about it.
        pg.execute(f"UPDATE {table} SET {column}=%s", (mark,))
    reply = world.browser().get(f"/api/v1/items/{special['event.event_key']}")
    assert reply.status_code == 200, reply.text
    found = reply.json()
    # The address of the item, which the page needs beside what it shows.
    address = {"key": found.pop("key"), "recording": found.pop("recording")}
    assert address["key"] == special["event.event_key"]
    seen = Counter(one for one in _values(found) if not isinstance(one, bool) and one is not None)
    wrong = {}
    for name, mark in marks.items():
        if name == "event.event_key" or name in left:
            continue
        shown = (
            mark.isoformat(timespec="microseconds").replace("+00:00", "Z")
            if isinstance(mark, datetime)
            else mark
        )
        if seen[shown] != 1 and name not in ("document.part", "transcript.state"):
            wrong[name] = seen[shown]
    assert not wrong, "neither shown once nor listed as internal"
    assert found["transcripts"][0]["state"] == "done" and found["texts"][0]["part"] == "message"
    assert seen[-12.75] == 1
    assert [found["kind"], found["encrypted"]] == ["call", False]
    pg.execute("UPDATE transcript SET state='failed',text=NULL,failure='mark of failure'")
    again = world.browser().get(f"/api/v1/items/{address['key']}").json()
    assert again["transcripts"][0]["failure"] == "mark of failure"
