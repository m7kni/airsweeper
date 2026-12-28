"""Publish one reader's complete event set to an initialised PostgreSQL replica."""

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass

from airsweeper import listen_search
from airsweeper.harvest import evidence
from airsweeper.viewer import migrate


@dataclass(frozen=True)
class Event:
    """One normalised event. Body and fields are the two JSON objects used by listen_fill."""

    event_key: str
    protocol: str
    kind: str
    utc: str
    frequency_hz: int
    body: dict
    fields: dict


# Reuse the loader's typed projection, not its whole-source deletion or cleanup.
# Keep the temporary tables on a dedicated writer session across recording commits.
_INCOMING = "uid,rid,protocol,reader,version,kind,event_key,t,hz,v,f"
_PROJECTIONS = {
    "ready": f"{_INCOMING},pid,did,eid",
    "people": "eid,t,scheme,value,role,network",
    "owners": "eid,party_id",
}


def _projection():
    _, start, sql = listen_search._sql("fill").partition("-- Begin typed events")
    body, boundary, remaining = sql.partition("-- Hourly rollup")
    _, parties, remaining = remaining.partition("-- Repair parties")
    repair, end, _ = remaining.partition("-- Whole replica cleanup")
    if not all((start, boundary, parties, end)):
        raise ValueError("missing scoped import boundary")
    for table, columns in _PROJECTIONS.items():
        create = f"CREATE TEMP TABLE {table} ON COMMIT DROP AS"
        if body.count(create) != 1:
            raise ValueError(f"missing {table} projection")
        body = body.replace(create, f"INSERT INTO pg_temp.{table}({columns})")
    return body + repair


def _stage(pg, recording_id, reader, version, events):
    if pg.execute("SELECT to_regclass('pg_temp.incoming')").fetchone()[0] is None:
        pg.execute(
            """CREATE TEMP TABLE incoming(uid uuid PRIMARY KEY, rid int, protocol text NOT NULL,
            reader text, version text, kind event_kind, event_key text, t timestamptz, hz bigint,
            v jsonb, f jsonb);
            CREATE TEMP TABLE ready(LIKE incoming, pid smallint, did smallint, eid bigint);
            CREATE TEMP TABLE people(eid bigint,t timestamptz,scheme text,value text,role text,network text);
            CREATE TEMP TABLE owners(eid bigint,party_id bigint);
            CREATE TEMP TABLE affected_party(party_id bigint)""",
            prepare=False,
        )
    else:
        pg.execute("""TRUNCATE pg_temp.incoming,pg_temp.ready,pg_temp.people,pg_temp.owners,
            pg_temp.affected_party""")
    with pg.cursor().copy(f"COPY pg_temp.incoming({_INCOMING}) FROM STDIN") as copy:
        for row in events:
            if not re.fullmatch("[0-9a-f]{64}", row.event_key):
                raise ValueError("invalid event key")
            copy.write_row(
                (
                    row.event_key[:32],
                    recording_id,
                    row.protocol,
                    reader,
                    version,
                    row.kind,
                    row.event_key,
                    row.utc,
                    row.frequency_hz,
                    json.dumps(row.body, allow_nan=False),
                    json.dumps(row.fields, allow_nan=False),
                )
            )


def replace_reader(pg, recording_id: int, decoder_id: int, events: Iterable[Event]) -> None:
    """Replace exactly one registered recording and decoder pair, even with no events.

    Use a dedicated replica writer connection. On an idle connection this commits one
    publication. Within a recording transaction it uses a savepoint, so the caller can
    include the recording's other readers and completion mark in the same commit.
    """
    with pg.transaction():
        pg.execute("SELECT pg_advisory_xact_lock(119323301)")
        migrate.require_copy_marks(pg)
        pair = (recording_id, decoder_id)
        decoder = pg.execute(
            """SELECT d.name,d.version FROM recording r CROSS JOIN decoder d
            WHERE r.id=%s AND d.id=%s FOR KEY SHARE""",
            pair,
        ).fetchone()
        if decoder is None:
            raise ValueError("unknown recording or decoder")
        _stage(pg, recording_id, *decoder, events)
        legacy = pg.execute("SELECT to_regclass('radio.harvest_transcript')").fetchone()[0]
        if legacy:
            pg.execute(
                """INSERT INTO harvest_transcript(event_key,body,body_hash)
                SELECT e.event_key,d.text,d.text_hash FROM event e JOIN document d ON d.event_id=e.id
                WHERE e.recording_id=%s AND e.decoder_id=%s AND e.kind='call' AND NOT e.encrypted
                AND d.part='transcript' AND NOT EXISTS(SELECT FROM transcript t WHERE t.event_key=e.event_key)
                ON CONFLICT(event_key) DO UPDATE SET body=excluded.body,body_hash=excluded.body_hash""",
                pair,
            )
        pg.execute(
            """INSERT INTO pg_temp.affected_party(party_id)
            SELECT DISTINCT party_id FROM event_party JOIN event ON event.id=event_id
            WHERE recording_id=%s AND decoder_id=%s""",
            pair,
        )
        pg.execute("DELETE FROM event WHERE recording_id=%s AND decoder_id=%s", pair)
        pg.execute(_projection(), prepare=False)
        pg.execute("DELETE FROM batch WHERE recording_id=%s AND decoder_id=%s", pair)
        pg.execute("""INSERT INTO batch(recording_id,decoder_id,source_key,rows)
            SELECT rid,did,min(event_key),count(*) FROM pg_temp.ready GROUP BY rid,did""")
        if legacy:
            pg.execute("""INSERT INTO document(event_id,part,t,freq_hz,protocol_id,text,text_hash)
                SELECT r.eid,'transcript',r.t,r.hz,r.pid,h.body,h.body_hash
                FROM pg_temp.ready r JOIN harvest_transcript h USING(event_key)
                WHERE kind='call' AND v->>'encrypted'='0'
                AND EXISTS(SELECT FROM event WHERE id=r.eid AND NOT encrypted)
                AND NOT EXISTS(SELECT FROM transcript t WHERE t.event_key=r.event_key)
                ON CONFLICT(event_id,part) DO NOTHING""")
        evidence._summarise(pg, recording_id)
