"""Optional offline search replica. SQLite stays authoritative and is opened read-only."""

import argparse
import hashlib
import importlib
import json
import os
import stat
import sys
import time
from contextlib import closing, contextmanager
from contextvars import ContextVar
from itertools import batched
from pathlib import Path

from airsweeper import listen_pages, listen_store, listen_transcripts, telemetry
from airsweeper import listen_service_metrics as service_metrics
from airsweeper.listen_metadata import normalise, unconfirmed_sensor

_command_reports: ContextVar[bool] = ContextVar("search_command_reports", default=False)


def private(path: Path) -> str:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("private settings required")
    return path.read_text().strip()


@contextmanager
def activity(command, delay=0):
    totals = [0, 0]
    telemetry.update(seconds_waiting=delay)
    job = telemetry.start(kind="command")
    job.phase("load")
    start = time.monotonic()
    try:
        with job.reader(command):
            yield totals
    except BaseException as exc:
        job.finish(error=exc, reported=_command_reports.get() and isinstance(exc, Exception))
        raise
    else:
        read, written = totals
        job.stage("load", time.monotonic() - start, decoder=command, passed=read)
        job.stage("gate", 0, decoder=command, passed=read - written)
        job.stage("write", 0, decoder=command, passed=written, results=written)
        job.outcome(command, written)
        job.rows(written)
        job.finish()


# An unknown signal with no measured structure needs at least this much strength to count as real.
STRONG_DB = 10


def _sql(name):
    text = Path(__file__).with_name("listen_" + name + ".sql").read_text()
    if name == "indexes":
        text += "\n" + _sql("local_indexes")
    return text.replace("STRONG_DB", str(STRONG_DB))


def initialise(pg):
    from airsweeper.viewer import migrate

    pg.execute("SET search_path=radio,public")
    pg.execute("SET TIME ZONE 'UTC'")
    with pg.transaction():
        migrate.initialise_radio(pg)


def _call_query(db, source, *, historical=False):
    """Check exactly the calls visible in this snapshot, including failed calls."""
    if not db.execute("SELECT 1 FROM calls LIMIT 1").fetchone():
        return "SELECT * FROM calls"
    missing = ValueError(f"{source}: missing or invalid call observations; reload results")
    layout = db.execute("""SELECT type FROM main.sqlite_schema
        WHERE name='call_observations' COLLATE NOCASE""").fetchone()
    if (
        historical
        and layout is None
        and not db.execute("""SELECT 1 FROM main.sqlite_schema
        WHERE type='trigger' AND tbl_name='calls' AND sql LIKE '%call_observations%'""").fetchone()
    ):
        return """SELECT NULL AS observed_encrypted, NULL AS observed_available,
            'accepted_without_observations' AS historical_reason, c.* FROM calls c"""
    if not layout or layout[0] != "table":
        raise missing
    columns = {r[1] for r in db.execute("PRAGMA main.table_info(call_observations)")}
    if not {"call", "encrypted", "available"} <= columns:
        raise missing
    # Never bypass the temporary recording and reader filters on calls. A left
    # join makes a missing input an error rather than silently dropping a call.
    join = "FROM calls c LEFT JOIN main.call_observations o ON o.call=c.id"
    if db.execute(f"""SELECT 1 {join} GROUP BY c.id HAVING count(*)<>1
        OR typeof(o.encrypted)<>'integer' OR o.encrypted NOT IN (0,1)
        OR typeof(o.available)<>'integer' OR o.available NOT IN (0,1) LIMIT 1""").fetchone():
        raise missing
    return f"""SELECT o.encrypted AS observed_encrypted, o.available AS observed_available,
        NULL AS historical_reason, c.* {join}"""


def _without_nul(value):
    """PostgreSQL holds no NUL character in text or JSON. A decoded text can."""
    if isinstance(value, str):
        return value.replace("\0", "\ufffd")
    if isinstance(value, dict):
        cleaned = {}
        collisions = []
        # Prefer the original NUL-free key. Otherwise use a stable order for ties.
        for key in sorted(value):
            safe = key.replace("\0", "\ufffd")
            item = _without_nul(value[key])
            if key != safe and (safe in value or safe in cleaned):
                collisions.append((safe, item))
            else:
                cleaned[safe] = item
        # Assign suffixes only after reserving every key's usual sanitised name.
        suffixes = {}
        for key, item in collisions:
            suffix = suffixes.get(key, 2)
            while f"{key}#{suffix}" in cleaned:
                suffix += 1
            cleaned[f"{key}#{suffix}"] = item
            suffixes[key] = suffix + 1
        return cleaned
    if isinstance(value, list):
        return [_without_nul(v) for v in value]
    return value


def _broadcast_check(protocol, fields):
    """Recognise native checked broadcast output, not a declaration or measurement."""
    if fields.get("metadata_only") is not True or "partial_decode" in fields:
        return None
    reader = fields.get("decoder")
    classification = fields.get("classification")
    if fields.get("passed") is True:
        check = fields.get("check")
        if protocol == "rds" and check == "RDS block checks and offset sequence":
            if reader == "broadcast-fm" and classification is None:
                return check  # older retained harvest output
            blocks = fields.get("blocks")
            if (
                reader in ("metadata-rds", "metadata-wfm")
                and classification == "checked"
                and isinstance(fields.get("pi"), str)
                and type(blocks) is int
                and blocks >= 5
            ):
                return check
        if classification == "checked":
            blocks = fields.get("fic_blocks")
            if (
                protocol == "dab"
                and reader == "metadata-dab"
                and check == "DAB FIB CRC"
                and type(blocks) is int
                and blocks >= 2
                and type(fields.get("eid")) is int
            ):
                return check
            if (
                protocol == "gsm"
                and reader == "metadata-gsm"
                and check == "GSM SCH parity and SI3 Fire code"
                and all(type(fields.get(k)) is int for k in ("bsic", "lac", "cell_id", "arfcn"))
                and all(isinstance(fields.get(k), str) for k in ("mcc", "mnc"))
            ):
                return check
            if (
                protocol == "gsm"
                and reader == "metadata-gsm"
                and check == "GSM SCH parity"
                and type(fields.get("frame_number")) is int
                and type(fields.get("bsic")) is int
                and type(fields.get("arfcn")) is int
            ):
                return check
    facts = fields.get("facts")
    if not isinstance(facts, dict):
        return None
    if protocol == "dvb-t" and reader == "dvbt-tps" and fields.get("classification") == "checked":
        blocks = facts.get("blocks")
        if type(blocks) is int and blocks > 0:
            return "DVB-T TPS BCH"
    if (
        protocol == "dvb-t2"
        and reader == "dvbt2-l1"
        and fields.get("classification") == "checked"
        and type(facts.get("blocks")) is int
        and facts["blocks"] == 1
        and all(
            type(facts.get(key)) is int and 0 <= facts[key] <= 65535
            for key in ("cell_id", "network_id", "t2_system_id")
        )
    ):
        return "DVB-T2 L1-pre CRC, BCH and LDPC"
    if (
        protocol in ("lte", "nr")
        and reader == "metadata-" + protocol
        and fields.get("classification") == "broadcast"
    ):
        cells = facts.get("transmitters")
        if (
            isinstance(cells, list)
            and cells
            and all(isinstance(cell, dict) and type(cell.get("pci")) is int for cell in cells)
        ):
            check = protocol.upper() + " PBCH CRC"
            if any(type(cell.get("cell_id")) is int and cell.get("plmns") for cell in cells):
                check += " and SIB1 transport CRC"
            return check
    return None


def _rows(db, table, query=None):
    if table == "calls" and query is None:
        query = _call_query(db, "listen")
    query = query or f"SELECT * FROM {table}"
    labels = listen_pages.conflicts(db) if table == "messages" else {}
    if table == "messages":
        query = """SELECT m.*,p.latitude,p.longitude,p.altitude,p.speed,p.course,p.format,p.call
                 FROM messages m LEFT JOIN positions p ON p.message=m.id"""
    for row in db.execute(query):
        doc = dict(row)
        if table == "calls" and doc["historical_reason"] is None:
            doc["observed_encrypted"] = bool(doc["observed_encrypted"])
            doc["observed_available"] = bool(doc["observed_available"])
        if doc.get("raw") is not None:
            doc["raw"] = doc["raw"].hex()
        fields = normalise(json.loads(doc.pop("fields")), doc["protocol"], table, columns=doc)
        if (
            table == "messages"
            and "partial_decode" not in fields
            and doc["protocol"] == "pocsag"
            and listen_pages.project(fields, doc["passed"], labels.get(doc["id"]))
        ):
            doc["text"] = None
        # Metadata observations have no SQLite passed column. Only the native
        # checked service, not a declared broadcast channel, supplies a verdict.
        if table == "observations" and (check := _broadcast_check(doc["protocol"], fields)):
            doc["passed"] = 1
            fields["check"] = check
        # Preserve the short check in the source. It does not certify the report.
        if (
            table == "messages"
            and doc["passed"] == 1
            and unconfirmed_sensor(doc["protocol"], fields)
        ):
            doc["passed"] = None
            fields.pop("passed", None)
        if table == "observations" and doc.get("raw") is None:
            raw = fields.get("frame_hex")
            if raw is None and isinstance(fields.get("decoded"), dict):
                raw = fields["decoded"].get("frame_hex")
            if raw is None and isinstance(fields.get("facts"), dict):
                raw = fields["facts"].get("frame_hex")
            if (
                isinstance(raw, str)
                and raw
                and len(raw) % 2 == 0
                and all(ch in "0123456789abcdefABCDEF" for ch in raw)
            ):
                doc["raw"] = raw.lower()
        body = json.dumps(doc, sort_keys=True, allow_nan=False)
        detail = json.dumps(fields, sort_keys=True, allow_nan=False)
        # The escape also matches a literal backslash-u0000, so clean the values, not the JSON.
        # The digest below covers what is loaded, and is unchanged for a row without a NUL.
        if "\\u0000" in body or "\\u0000" in detail:
            doc, fields = _without_nul(doc), _without_nul(fields)
            body = json.dumps(doc, sort_keys=True, allow_nan=False)
            detail = json.dumps(fields, sort_keys=True, allow_nan=False)
        key = doc["event_key"]
        # Refresh existing position replicas once when the unit mapping changes.
        version = "position-v2:" if doc.get("latitude") is not None else ""
        digest = hashlib.sha256((version + body + detail).encode()).hexdigest()
        kind = {
            "observations": "signal",
            "calls": "call",
            "messages": "message" if doc.get("text") else "frame",
        }[table]
        yield (
            key[:32],
            digest,
            doc["recording"],
            doc["protocol"],
            fields.get("decoder") or doc.get("decoder") or doc["protocol"],
            fields.get("decoder_version") or doc.get("version"),
            kind,
            key,
            doc["utc"],
            doc["frequency_hz"],
            body,
            detail,
            doc["run"],
        )


def _source(path: Path):
    return hashlib.sha256(os.fsencode(path.resolve())).hexdigest()


def _replace_recording(pg, owner, rid, digest, topup):
    """A sealed recording owns the entire batch. Nothing else can share its rows.

    A top-up keeps every call and message row, and replaces only the signals.
    """
    from airsweeper import listen_replace

    prior = pg.execute(
        "SELECT recording_id FROM harvest_source WHERE source=%s", (owner,)
    ).fetchone()
    if prior and prior[0] != rid:
        raise ValueError("recording identity changed")
    pg.execute(
        """INSERT INTO harvest_source(source,recording_id,digest) VALUES(%s,%s,%s)
        ON CONFLICT(source) DO UPDATE SET digest=excluded.digest""",
        (owner, rid, digest),
    )
    if prior:
        pg.execute(
            """INSERT INTO pg_temp.removed(id)
              SELECT id FROM event WHERE recording_id=%s AND (kind='signal' OR NOT %s)""",
            (rid, topup),
        )
        # Text with no model behind it, from an earlier release. The database rebuilds the rest.
        pg.execute("""INSERT INTO harvest_transcript(event_key,body,body_hash) SELECT e.event_key,d.text,d.text_hash
            FROM removed r JOIN event e ON r.id=e.id JOIN document d ON d.event_id=e.id
            WHERE d.part='transcript' AND e.kind='call' AND NOT e.encrypted
            AND NOT EXISTS(SELECT FROM transcript t WHERE t.event_key=e.event_key)
            ON CONFLICT(event_key) DO UPDATE SET body=excluded.body,body_hash=excluded.body_hash""")
        pg.execute("""INSERT INTO pg_temp.affected_party(party_id)
            SELECT DISTINCT party_id FROM event_party JOIN removed ON removed.id=event_id""")
        pg.execute("DELETE FROM event USING removed WHERE event.id=removed.id")
    pg.execute(listen_replace._projection(), prepare=False)
    pg.execute("DELETE FROM batch WHERE recording_id=%s", (rid,))
    pg.execute(
        """INSERT INTO batch(recording_id,decoder_id,source_key,rows)
          SELECT recording_id,decoder_id,min(event_key),count(*) FROM event
          WHERE recording_id=%s GROUP BY 1,2""",
        (rid,),
    )
    pg.execute("""INSERT INTO document(event_id,part,t,freq_hz,protocol_id,text,text_hash)
          SELECT r.eid,'transcript',r.t,r.hz,r.pid,h.body,h.body_hash
          FROM ready r JOIN harvest_transcript h USING(event_key)
          WHERE kind='call' AND v->>'encrypted'='0'
          AND EXISTS(SELECT FROM event WHERE id=r.eid AND NOT encrypted OFFSET 0)
          AND NOT EXISTS(SELECT FROM transcript t WHERE t.event_key=r.event_key) ON CONFLICT(event_id,part) DO NOTHING""")


def sync(
    pg,
    path: Path,
    *,
    invalidated: set[str] | None = None,
    recording: int | None = None,
    owner: str | None = None,
    part: str = "all",
    digest: str | None = None,
    sidecars=None,
    historical: bool = False,
):
    """Only offline accepted results may use historical mode for old layouts."""
    if (recording is not None or part != "all" or historical) and not owner:
        raise ValueError("scoped recording needs an independent owner")
    from airsweeper.viewer import migrate

    source = owner or _source(path)
    counts = [0, 0, 0]
    with (
        telemetry.queued(),
        closing(listen_store._open(path, read_only=True, immutable=bool(owner))) as db,
        pg.transaction(),
    ):
        pg.execute("SELECT pg_advisory_xact_lock(119323301)")
        migrate.require_copy_marks(pg)
        cluster = pg.execute("SELECT to_regclass('radio.harvest_source')").fetchone()[0] is not None
        if bool(owner) != cluster:
            raise ValueError("use a separate schema for single-source recordings")
        if owner and (not digest or part != "events"):
            raise ValueError("need a sealed calls and messages source")
        if recording is not None:
            # Filtering views keep message positions and call transcripts on the ordinary import path.
            for table in ("recordings", "calls", "messages", "observations"):
                field = "id" if table == "recordings" else "recording"
                db.execute(
                    f"CREATE TEMP VIEW {table} AS SELECT * FROM main.{table} WHERE {field}={int(recording)}"
                )
        if owner and db.execute("SELECT count(*) FROM recordings").fetchone()[0] != 1:
            raise ValueError("expected one recording")
        db.execute("BEGIN")
        if db.execute("pragma user_version").fetchone()[0] != 2:
            raise ValueError("upgrade SQLite with the writer first")
        calls = _call_query(db, source, historical=historical)
        if owner:
            from airsweeper import listen_replace
            from airsweeper.harvest import evidence

            loaded = pg.execute(
                "SELECT loader FROM harvest_source WHERE source=%s AND digest=%s", (owner, digest)
            ).fetchone()
            if loaded and loaded[0] >= evidence.LOADER:
                return counts
            topup = bool(loaded)
            listen_replace._prepare(pg)
        else:
            pg.execute("""CREATE TEMP TABLE seen(uid uuid PRIMARY KEY) ON COMMIT DROP;
            CREATE TEMP TABLE changed(uid uuid PRIMARY KEY) ON COMMIT DROP;
            CREATE TEMP TABLE incoming(uid uuid PRIMARY KEY,digest text,rid int,protocol text,reader text,version text,
               kind event_kind,event_key text,t timestamptz,hz bigint,v jsonb,f jsonb) ON COMMIT DROP;""")
        runs = {r["id"]: dict(r) for r in db.execute("select * from runs")}
        # A changed row remains pending until the replica transaction commits.
        produced = (
            dict(db.execute("SELECT id,unixepoch(coalesce(ended,started)) FROM runs"))
            if telemetry.enabled()
            else {}
        )
        oldest = time.time()
        pg.execute("DELETE FROM import_run WHERE source=%s", (source,))
        with pg.cursor().copy("COPY import_run(source,run_id,details) FROM STDIN") as copy:
            for i, run in runs.items():
                copy.write_row((source, i, json.dumps(run)))
        recs = {}
        for r in db.execute("""SELECT r.*,identity.uid,identity.location,coalesce(r.start,
            (select min(utc) from messages where recording=r.id),
            (select min(utc) from calls where recording=r.id),
            (select min(utc) from observations where recording=r.id)) origin FROM recordings r
            LEFT JOIN recording_identity identity ON identity.recording=r.id"""):
            if not r["origin"]:
                continue
            uid = r["uid"] or hashlib.sha256(r["path"].encode()).hexdigest()
            if len(uid) != 64 or not all(c in "0123456789abcdef" for c in uid):
                uid = hashlib.sha256(uid.encode()).hexdigest()
            values = (
                uid[:32],
                r["location"] or r["path"],
                r["radio"],
                r["origin"],
                r["seconds"],
                r["centre_hz"],
                r["rate"],
            )
            existing = None
            if not owner:
                # Under the import lock, update metadata only if it has changed. The
                # SELECT sees the same id whether or not the CTE updated the row.
                existing = pg.execute(
                    """WITH metadata(uid,path,radio,start,seconds,centre_hz,rate) AS (
                        VALUES(%s::uuid,%s::text,%s::text,%s::timestamptz,%s::float8,%s::bigint,%s::int)
                    ), updated AS (
                        UPDATE recording r SET (path,radio,start,seconds,centre_hz,rate) =
                            (m.path,m.radio,m.start,m.seconds,m.centre_hz,m.rate)
                        FROM metadata m WHERE r.uid=m.uid
                        AND (r.path,r.radio,r.start,r.seconds,r.centre_hz,r.rate) IS DISTINCT FROM
                            (m.path,m.radio,m.start,m.seconds,m.centre_hz,m.rate)
                    )
                    SELECT r.id FROM recording r JOIN metadata USING(uid)""",
                    values,
                ).fetchone()
            if existing is None:
                existing = pg.execute(
                    """INSERT INTO recording(uid,path,radio,start,seconds,centre_hz,rate)
                    VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(uid) DO UPDATE SET path=excluded.path,
                    radio=excluded.radio,start=excluded.start,seconds=excluded.seconds,
                    centre_hz=excluded.centre_hz,rate=excluded.rate RETURNING id""",
                    values,
                ).fetchone()
            recs[r["id"]] = existing[0]
        tables = {"messages": None, "calls": calls, "observations": None}
        if owner:
            [(local,)] = db.execute("SELECT id FROM recordings")
            sources = [("main", local, None)]
            db.execute("CREATE TEMP VIEW heard AS SELECT * FROM observations")
            tables["observations"] = f"SELECT * FROM heard WHERE {evidence.SIGNAL}"
            if topup:
                tables = {"observations": tables["observations"]}
        for table, query in tables.items():
            for chunk in batched(_rows(db, table, query), 2048, strict=False):
                stamp = max(path.stat().st_mtime, _wal_time(path))
                with activity("sync", max(0, time.time() - stamp)) as totals, pg.cursor() as cur:
                    keys = [v[0] for v in chunk]
                    past = {}
                    if not owner:
                        past = {
                            uid.hex: d
                            for uid, d in cur.execute(
                                "SELECT uid,digest FROM import_source WHERE source=%s AND uid=ANY(%s::uuid[])",
                                (source, keys),
                            )
                        }
                        with cur.copy("COPY seen(uid) FROM STDIN") as copy:
                            for key in keys:
                                copy.write_row((key,))
                    changed = [item for item in chunk if past.get(item[0]) != item[1]]
                    if changed:
                        if produced:
                            oldest = min(
                                oldest, min(produced.get(item[-1]) or oldest for item in changed)
                            )
                            telemetry.oldest(oldest)
                        with cur.copy(
                            "COPY incoming(uid,digest,rid,protocol,reader,version,kind,event_key,t,hz,v,f) FROM STDIN"
                        ) as copy:
                            for v in changed:
                                copy.write_row(
                                    (
                                        *v[:2],
                                        recs[v[2]],
                                        v[3],
                                        v[4],
                                        v[5] or runs[v[-1]]["version"],
                                        *v[6:-1],
                                    )
                                )
                    totals[:] = [len(keys), len(changed)]
                    counts[0] += len(keys)
                    counts[1] += len(changed)
        if not owner and db.execute("pragma foreign_key_check").fetchone():
            raise ValueError("inconsistent source")
        if owner:
            if len(recs) != 1:
                raise ValueError("recording lacks a start time")
            [rid] = recs.values()
            parent = evidence.clip_parent(pg, r["location"] or r["path"])
            if parent == rid:
                raise ValueError("clip cannot be its own parent")
            repeated = evidence.repeats(pg, parent) if parent is not None else None
            _replace_recording(pg, owner, rid, digest, topup)
            versions = {i: run["version"] for i, run in runs.items()}
            counts[1] += evidence.load(
                pg, db, sources, rid, versions, sidecars, parent=parent, repeated=repeated
            )
            listen_transcripts.load(pg, db, source, schemas=[schema for schema, *_ in sources])
            pg.execute(
                "UPDATE harvest_source SET loader=%s WHERE source=%s", (evidence.LOADER, owner)
            )
            return counts
        # Separate from the calls: a new transcript must not replace an event.
        listen_transcripts.load(pg, db, source, whole=True)
        db.rollback()
        pg.execute(
            """INSERT INTO import_source(source,uid,digest) SELECT %s,uid,digest FROM incoming
          ON CONFLICT(source,uid) DO UPDATE SET digest=excluded.digest""",
            (source,),
        )
        # Another database may hold a different version of the same event.
        # Once an owner leaves, every surviving owner must replay its version.
        survivors = pg.execute(
            """UPDATE import_source i SET digest=NULL FROM import_source old
               WHERE old.source=%s AND i.uid=old.uid AND i.source<>old.source
               AND NOT EXISTS (SELECT FROM seen WHERE uid=old.uid)
               RETURNING i.source""",
            (source,),
        )
        if invalidated is not None:
            invalidated.update(row[0] for row in survivors)
        counts[2] = pg.execute(
            """WITH gone AS (DELETE FROM import_source WHERE source=%s AND NOT EXISTS
            (SELECT FROM seen WHERE uid=import_source.uid) RETURNING uid)
            INSERT INTO changed(uid) SELECT uid FROM gone WHERE NOT EXISTS
            (SELECT FROM import_source i WHERE i.uid=gone.uid AND i.source<>%s)""",
            (source, source),
        ).rowcount
        calls_changed = False
        if counts[1] or counts[2]:
            if pg.execute("""SELECT EXISTS(SELECT FROM incoming i JOIN event e ON i.uid=e.uid
                         WHERE i.event_key<>e.event_key)""").fetchone()[0]:
                raise ValueError("event key collision")
            pg.execute("INSERT INTO changed(uid) SELECT uid FROM incoming")
            calls_changed = pg.execute("""SELECT EXISTS(SELECT FROM incoming WHERE kind='call')
                OR EXISTS(SELECT FROM changed JOIN event USING(uid) WHERE kind='call')""").fetchone()[
                0
            ]
            pg.execute(_sql("fill"), prepare=False)
        if pg.execute("SELECT to_regclass('radio.event_uid')").fetchone()[0] is None:
            # Keep global UID uniqueness on plain copies. A dedicated replica
            # supplies its own key when it installs these indexes before loading.
            pg.execute(
                _sql("indexes").replace(
                    "event_uid ON event(uid)", "event_uid ON event(uid) INCLUDE (recording_id)"
                ),
                prepare=False,
            )
        from airsweeper.listen_conversations import VERSION, rebuild

        # Keep the idle sync loop read-only for an up-to-date conversation index.
        if (
            calls_changed
            or pg.execute("SELECT to_regclass('radio.conversations')").fetchone()[0] is None
            or pg.execute("SELECT version FROM conversations LIMIT 1").fetchone()
            not in (None, (VERSION,))
        ):
            rebuild(pg, replica=True)
    if not counts[0]:
        with activity("sync"):
            pass
    return counts


def _wal_time(path):
    try:
        return Path(str(path) + "-wal").stat().st_mtime
    except FileNotFoundError:
        return 0


def command(argv):
    parser = argparse.ArgumentParser(prog="airsweeper listen " + argv[0])
    parser.add_argument("--dsn-file", required=True, type=Path)
    parser.add_argument("--loop", type=int, default=0, metavar="SECONDS")
    if argv[0] == "sync":
        parser.add_argument("--database", action="append", required=True, type=Path)
    else:
        parser.add_argument("--settings", required=True, type=Path)
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument(
            "--prepare", action="store_true", help="upgrade the search copy without sending text"
        )
        mode.add_argument(
            "--execute", action="store_true", help="permit text to leave the database"
        )
    args = parser.parse_args(argv[1:])
    if args.loop < 0:
        parser.error("use a nonnegative interval")
    telemetry.init("radio-" + argv[0], instance="main", source=__file__, decoders=("sync", "embed"))
    reporter = _command_reports.set(True)
    try:
        pg = importlib.import_module("psycopg")
        with (
            service_metrics.command(),
            pg.connect(private(args.dsn_file), autocommit=True, connect_timeout=12) as conn,
        ):
            if argv[0] == "sync":
                initialise(conn)
            elif args.prepare:
                # Keep the initialisation lock until the indexes are ready.
                # Existing copies have event_uid so skip the first-load SQL.
                with conn.transaction():
                    initialise(conn)
                    conn.execute(_sql("local_indexes"), prepare=False)
                return 0
            while True:
                if argv[0] == "sync":
                    invalidated: set[str] = set()
                    for path in args.database:
                        read, written, removed = sync(conn, path, invalidated=invalidated)
                        invalidated.discard(_source(path))
                        print(
                            "read",
                            read,
                            "written",
                            written,
                            "skipped",
                            read - written,
                            "removed",
                            removed,
                            flush=True,
                        )
                    # A later deletion can invalidate an earlier input. Re-read
                    # just those paths before returning even in single-pass use.
                    for path in args.database:
                        if _source(path) in invalidated:
                            sync(conn, path)
                else:
                    from airsweeper.listen_embed import embed

                    embed(conn, json.loads(private(args.settings)), args.execute)
                if not args.loop:
                    return 0
                time.sleep(args.loop)
    except Exception as exc:  # noqa: BLE001 - never echo client exceptions or statements
        # Neither database diagnostics nor response bodies are safe to print.
        telemetry.start(kind="command").finish(error=exc)
        print("search operation failed", type(exc).__name__, file=sys.stderr)
        return 1
    finally:
        _command_reports.reset(reporter)
        telemetry.shutdown()
