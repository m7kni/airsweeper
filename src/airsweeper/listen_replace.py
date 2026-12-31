"""Publish complete reader results under the loader lock, without attaching SQLite stores."""

import hashlib
import json
import re
from collections.abc import Iterable
from contextlib import ExitStack, closing
from dataclasses import dataclass
from pathlib import Path

from airsweeper import listen_search, listen_store, listen_transcripts
from airsweeper.harvest import evidence
from airsweeper.viewer import migrate


@dataclass(frozen=True)
class Event:
    """Call bodies require boolean observed_encrypted and observed_available."""

    event_key: str
    protocol: str
    kind: str
    utc: str
    frequency_hz: int
    body: dict
    fields: dict


_INCOMING = "uid,rid,protocol,reader,version,kind,event_key,t,hz,v,f"
_PROJECTIONS = {
    "ready": f"{_INCOMING},digest,pid,did,eid",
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


def _prepare(pg):
    pg.execute("SELECT pg_advisory_xact_lock(119323301)")
    migrate.require_copy_marks(pg)
    # DROP SCHEMA radio CASCADE removes the enum columns, not the session's
    # temporary tables. Both staging rows must use the current enum before COPY.
    incoming, typed = pg.execute("""SELECT to_regclass('pg_temp.incoming'),
        (SELECT count(*) FROM pg_attribute
         WHERE attrelid IN (to_regclass('pg_temp.incoming'),to_regclass('pg_temp.ready'))
         AND attname='kind' AND NOT attisdropped AND atttypid=to_regtype('radio.event_kind'))""").fetchone()
    if typed != 2:
        if incoming is not None:
            pg.execute("""DROP TABLE IF EXISTS pg_temp.incoming,pg_temp.ready,pg_temp.people,
                pg_temp.owners,pg_temp.affected_party,pg_temp.removed""")
        pg.execute(
            """CREATE TEMP TABLE incoming(uid uuid PRIMARY KEY, rid int, protocol text NOT NULL,
            reader text, version text, kind event_kind, event_key text, t timestamptz, hz bigint,
            v jsonb, f jsonb, digest text);
            CREATE TEMP TABLE removed(id bigint PRIMARY KEY);
            CREATE TEMP TABLE ready(LIKE incoming, pid smallint, did smallint, eid bigint);
            CREATE TEMP TABLE people(eid bigint,t timestamptz,scheme text,value text,role text,network text);
            CREATE TEMP TABLE owners(eid bigint,party_id bigint);
            CREATE TEMP TABLE affected_party(party_id bigint)""",
            prepare=False,
        )
    else:
        pg.execute("""TRUNCATE pg_temp.incoming,pg_temp.ready,pg_temp.people,pg_temp.owners,
            pg_temp.affected_party,pg_temp.removed""")


def _publish(pg, recording_id, decoders):
    scope = (recording_id, decoders)
    legacy = pg.execute("SELECT to_regclass('radio.harvest_transcript')").fetchone()[0]
    if legacy:
        pg.execute(
            """INSERT INTO harvest_transcript(event_key,body,body_hash)
            SELECT e.event_key,d.text,d.text_hash FROM event e JOIN document d ON d.event_id=e.id
            WHERE e.recording_id=%s AND e.decoder_id=ANY(%s::smallint[]) AND e.kind='call' AND NOT e.encrypted
            AND d.part='transcript' AND NOT EXISTS(SELECT FROM transcript t WHERE t.event_key=e.event_key)
            ON CONFLICT(event_key) DO UPDATE SET body=excluded.body,body_hash=excluded.body_hash""",
            scope,
        )
    pg.execute(
        """INSERT INTO pg_temp.affected_party(party_id)
        SELECT DISTINCT party_id FROM event_party JOIN event ON event.id=event_id
        WHERE recording_id=%s AND decoder_id=ANY(%s::smallint[])""",
        scope,
    )
    pg.execute("DELETE FROM event WHERE recording_id=%s AND decoder_id=ANY(%s::smallint[])", scope)
    pg.execute(_projection(), prepare=False)
    pg.execute("DELETE FROM batch WHERE recording_id=%s AND decoder_id=ANY(%s::smallint[])", scope)
    pg.execute("""INSERT INTO batch(recording_id,decoder_id,source_key,rows)
        SELECT rid,did,min(event_key),count(*) FROM pg_temp.ready GROUP BY rid,did""")
    if legacy:
        pg.execute("""INSERT INTO document(event_id,part,t,freq_hz,protocol_id,text,text_hash)
            SELECT r.eid,'transcript',r.t,r.hz,r.pid,h.body,h.body_hash
            FROM pg_temp.ready r JOIN harvest_transcript h USING(event_key)
            WHERE kind='call' AND v->>'encrypted'='0'
            AND EXISTS(SELECT FROM event WHERE id=r.eid AND NOT encrypted OFFSET 0)
            AND NOT EXISTS(SELECT FROM transcript t WHERE t.event_key=r.event_key)
            ON CONFLICT(event_id,part) DO NOTHING""")
    evidence._summarise(pg, recording_id)


def replace_reader(pg, recording_id: int, decoder_id: int, events: Iterable[Event]) -> None:
    """Replace one registered pair, including an empty result, on a dedicated writer session."""
    with pg.transaction():
        _prepare(pg)
        decoder = pg.execute(
            """SELECT d.name,d.version FROM recording r CROSS JOIN decoder d
            WHERE r.id=%s AND d.id=%s FOR KEY SHARE""",
            (recording_id, decoder_id),
        ).fetchone()
        if decoder is None:
            raise ValueError("unknown recording or decoder")
        with pg.cursor().copy(f"COPY pg_temp.incoming({_INCOMING}) FROM STDIN") as copy:
            for row in events:
                if not re.fullmatch("[0-9a-f]{64}", row.event_key):
                    raise ValueError("invalid event key")
                if row.kind == "call" and (
                    not isinstance(row.body.get("observed_encrypted"), bool)
                    or not isinstance(row.body.get("observed_available"), bool)
                    or row.body.get("historical_reason") is not None
                ):
                    raise ValueError("reader: invalid call observations; reload results")
                copy.write_row(
                    (
                        row.event_key[:32],
                        recording_id,
                        row.protocol,
                        *decoder,
                        row.kind,
                        row.event_key,
                        row.utc,
                        row.frequency_hz,
                        json.dumps(row.body, allow_nan=False),
                        json.dumps(row.fields, allow_nan=False),
                    )
                )
        _publish(pg, recording_id, [decoder_id])


def _recording(pg, db, local, owner):
    row = db.execute(
        """SELECT r.*,i.uid,i.location FROM recordings r
        JOIN recording_identity i ON i.recording=r.id WHERE r.id=?""",
        (local,),
    ).fetchone()
    if not row or not row["start"]:
        raise ValueError("recording lacks a start time or identity")
    uid = row["uid"]
    if not re.fullmatch("[0-9a-f]{64}", uid):
        uid = hashlib.sha256(uid.encode()).hexdigest()
    path = row["location"] or row["path"]
    prior = pg.execute(
        """SELECT r.id,r.uid FROM recording r JOIN harvest_source s ON s.recording_id=r.id
        WHERE s.source=%s FOR UPDATE""",
        (owner,),
    ).fetchone()
    if prior:
        if prior[1].hex != uid[:32]:
            raise ValueError("recording identity changed")
        return prior[0], path
    (rid,) = pg.execute(
        """INSERT INTO recording(uid,path,radio,start,seconds,centre_hz,rate)
        VALUES(%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
        (uid[:32], path, row["radio"], row["start"], row["seconds"], row["centre_hz"], row["rate"]),
    ).fetchone()
    return rid, path


def _selection(db, local, chosen, source):
    db.create_function("selected", 1, chosen.__contains__)
    for table in ("calls", "messages"):
        db.execute(
            f"CREATE TEMP VIEW {table} AS SELECT * FROM main.{table} WHERE recording={local} AND selected(decoder)"
        )
    return listen_search._call_query(db, source)


def _events(pg, db, local, rid, folder, chosen, versions, seen, calls):
    # The first selected source owns a shared fallback observation, even when
    # another decoder reports it too. Use full keys, never a SQLite row number.
    db.create_function("unseen", 1, lambda key: key not in seen)
    db.execute(f"""CREATE TEMP VIEW heard AS SELECT * FROM main.observations WHERE recording={local}
        AND selected(json_extract(fields,'$.decoder')) AND unseen(event_key)""")
    with pg.cursor().copy(f"COPY pg_temp.incoming({_INCOMING}) FROM STDIN") as copy:
        for table, query in (
            ("messages", None),
            ("calls", calls),
            ("observations", f"SELECT * FROM heard WHERE {evidence.SIGNAL}"),
        ):
            for row in listen_search._rows(db, table, query):
                uid, _, _, protocol, reader, version, kind, key, utc, hz, body, fields, run = row
                if reader not in chosen:
                    raise ValueError("event outside selected reader set")
                if table == "calls":
                    doc = json.loads(body)
                    if doc.get("mp3"):
                        doc["mp3"] = (
                            None
                            if doc["encrypted"]
                            else str(folder / "audio" / Path(doc["mp3"]).name)
                        )
                    body = json.dumps(doc, allow_nan=False)
                copy.write_row(
                    (
                        uid,
                        rid,
                        protocol,
                        reader,
                        version or versions[run],
                        kind,
                        key,
                        utc,
                        hz,
                        body,
                        fields,
                    )
                )


def _affected_readers(pg, rid, sources, changed):
    """A kept reader can gain or lose a shared observation when source order changes."""
    kept = {name for _, _, readers, _ in sources for name in readers} - changed
    if not kept:
        return changed
    # Compare the new first source for each full key with what was published.
    # A burst stores only the UUID prefix. Never use that prefix to choose a winner.
    expected = set()
    seen = set()
    for db, local, readers, _ in sources:
        selected = set(readers)
        for key, name, signal in db.execute(
            f"""SELECT event_key,json_extract(fields,'$.decoder'),{evidence.SIGNAL}
            FROM main.observations WHERE recording=?""",
            (local,),
        ):
            if name in selected and key not in seen:
                seen.add(key)
                if name in kept:
                    expected.add((name, key if signal else key[:32]))
    affected = set(changed)
    for row in pg.execute(
        """SELECT d.name,e.event_key FROM event e JOIN decoder d ON d.id=e.decoder_id
        WHERE e.recording_id=%s AND e.kind='signal' AND d.name=ANY(%s::text[])
        UNION ALL SELECT d.name,replace(b.uid::text,'-','') FROM burst b JOIN decoder d ON d.id=b.decoder_id
        WHERE b.recording_id=%s AND d.name=ANY(%s::text[])""",
        (rid, sorted(kept), rid, sorted(kept)),
    ):
        if row in expected:
            expected.remove(row)
        else:
            affected.add(row[0])
    affected.update(name for name, _ in expected)
    return affected


def replace_sources(pg, owner, digest, inputs, changed, sidecars):
    """Publish only the winning readers that changed. The caller commits their winner rows too."""
    with pg.transaction(), ExitStack() as stack:
        _prepare(pg)
        prior = pg.execute(
            "SELECT recording_id,digest,loader FROM harvest_source WHERE source=%s", (owner,)
        ).fetchone()
        sources = [
            (
                stack.enter_context(
                    closing(listen_store._open(path, read_only=True, immutable=True))
                ),
                int(local),
                readers,
                folder,
            )
            for path, local, readers, folder in inputs
        ]
        changed = _affected_readers(pg, prior[0] if prior else None, sources, changed)
        calls = {}
        selected = set()
        for index, (db, local, readers, _) in enumerate(sources):
            chosen = changed.intersection(readers)
            if selected.intersection(chosen):
                raise ValueError("ambiguous reader source")
            selected.update(chosen)
            if chosen:
                calls[index] = _selection(db, local, chosen, f"{owner} input {index + 1}")
        if not inputs or selected != changed:
            raise ValueError("missing reader source")
        if prior and prior[1:] == (digest, evidence.LOADER):
            return
        names = evidence._Names(pg)
        setup = dict(sidecars or {})
        seen = set()
        readings = []
        pg.execute("DELETE FROM import_run WHERE source=%s", (owner,))
        for index, (db, local, readers, folder) in enumerate(sources):
            identity = db.execute(
                "SELECT uid FROM recording_identity WHERE recording=?", (local,)
            ).fetchone()
            if index == 0:
                original = identity
                rid, location = _recording(pg, db, local, owner)
                old = [
                    d
                    for (d,) in pg.execute(
                        "SELECT id FROM decoder WHERE name=ANY(%s::text[])", (sorted(changed),)
                    )
                ]
                for table in ("reading", "burst"):
                    pg.execute(
                        f"DELETE FROM {table} WHERE recording_id=%s AND decoder_id=ANY(%s::smallint[])",
                        (rid, old),
                    )
                for table in ("channel_level", "metadata_range"):
                    pg.execute(f"DELETE FROM {table} WHERE recording_id=%s", (rid,))
            elif identity != original:
                raise ValueError("recording identity changed")
            runs = {r["id"]: dict(r) for r in db.execute("SELECT * FROM runs")}
            with pg.cursor().copy("COPY import_run(source,run_id,details) FROM STDIN") as copy:
                for run, details in runs.items():
                    number = -((run - 1) * (len(inputs) - 1) + index) if index else run
                    copy.write_row((owner, number, json.dumps(details)))
            chosen = changed.intersection(readers)
            if chosen:
                versions = {k: v["version"] for k, v in runs.items()}
                _events(pg, db, local, rid, folder, chosen, versions, seen, calls[index])
                evidence._bursts(pg, db, rid, names, versions)
                readings.append(db)
            if index + 1 < len(inputs):
                # A kept reader's fallback observations still take precedence over
                # those in later results even though its rows are not rewritten.
                db.create_function("winner", 1, set(readers).__contains__)
                seen.update(
                    key
                    for (key,) in db.execute(
                        """SELECT event_key FROM main.observations WHERE recording=?
                    AND winner(json_extract(fields,'$.decoder'))""",
                        (local,),
                    )
                )
            evidence.coverage(pg, db, ("main", local, chosen), rid, names, setup)
        parent = evidence.clip_parent(pg, location)
        if parent == rid:
            raise ValueError("clip cannot be its own parent")
        if parent is not None:
            setup["clip_repeats"] = evidence.repeats(pg, parent)
        _publish(pg, rid, old)
        for db in readings:
            listen_transcripts.load(pg, db, owner)
        pg.execute("UPDATE recording SET setup=%s WHERE id=%s", (json.dumps(setup), rid))
        pg.execute(
            """INSERT INTO harvest_source(source,recording_id,digest) VALUES(%s,%s,%s)
            ON CONFLICT(source) DO UPDATE SET digest=excluded.digest""",
            (owner, rid, digest),
        )
        pg.execute("UPDATE harvest_source SET loader=%s WHERE source=%s", (evidence.LOADER, owner))
