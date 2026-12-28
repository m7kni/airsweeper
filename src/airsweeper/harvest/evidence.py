"""Load what a sealed recording holds beyond calls and messages, always as whole recordings."""

import hashlib
import json
import re
from contextlib import closing
from pathlib import Path

from airsweeper import listen_search

from . import move_schema

# Raise this when a loaded recording needs more rows. The next load tops it up.
LOADER = 2
# A null strength is not strong. Facts alone can describe a search that found nothing.
SIGNAL = f"""(protocol<>'unknown' OR symbol_rate IS NOT NULL OR sync IS NOT NULL OR layout IS NOT NULL
 OR coalesce(json_extract(fields,'$.snr_db'),-999)>={listen_search.STRONG_DB})"""
VIEWER = {
    "burst_page": "burst(t,uid) WHERE NOT empty",
    "event_calls": "event(t) WHERE kind='call'",
    "event_call_key": "event(encode(event_key_bytes,'hex')) WHERE kind='call'",
    "event_messages": "event(t) WHERE kind='message'",
    "event_signals": "event(t) WHERE kind='signal'",
    "event_encrypted": "event(t) WHERE encrypted",
    "event_strong": "event(t) WHERE snr_db>=30",
}
ACTIVITY = """INSERT INTO activity_hour(hour,protocol_id,freq_mhz,kind,events,seconds) SELECT hour,protocol_id,(freq_hz/1000000)::smallint,kind,
 sum(events),sum(seconds::float8) FROM recording_activity {} GROUP BY 1,2,3,4"""


def migrate(pg):
    """Add the empty tables. Existing rows are neither read nor rewritten."""
    if pg.execute("SELECT to_regclass('radio.burst')").fetchone()[0]:
        return
    with pg.transaction():
        # Every loader holds this lock, so none can be part way through a recording.
        pg.execute("SELECT pg_advisory_xact_lock(119323301)")
        if pg.execute("SELECT to_regclass('radio.burst')").fetchone()[0]:
            return
        pg.execute("SET LOCAL lock_timeout='10s'")  # a long query must not queue others behind us
        pg.execute(listen_search._sql("harvest"), prepare=False)
        if not pg.execute("SELECT EXISTS(SELECT FROM event)").fetchone()[0]:
            for name, target in VIEWER.items():
                pg.execute(f"CREATE INDEX {name} ON {target}")


def indexes(pg):
    """Build each missing index without blocking a loader. Safe to run again after an interruption."""

    def valid(name):
        return pg.execute(
            "SELECT indisvalid FROM pg_index WHERE indexrelid=to_regclass(%s)", ("radio." + name,)
        ).fetchone()

    def build(name, target, state):
        if state:
            pg.execute(f"DROP INDEX CONCURRENTLY {name}")
        pg.execute(f"CREATE INDEX CONCURRENTLY {name} ON {target}")

    monthly = pg.execute("SELECT to_regclass('radio.hot_event') IS NOT NULL").fetchone()[0]
    for name, target in VIEWER.items():
        state = valid(name)
        if state == (True,):
            continue
        if monthly and name == "burst_page":
            # PostgreSQL cannot build a partitioned index concurrently. Build the
            # leaves first, then let the parent attach those matching indexes.
            if state:
                pg.execute("DROP INDEX burst_page")
            children = pg.execute(
                """SELECT inhrelid,inhrelid::regclass::text FROM pg_inherits
                WHERE inhparent='radio.burst'::regclass"""
            ).fetchall()
            for oid, child in children:
                leaf = f"burst_page_{oid}"
                existing = valid(leaf)
                if existing != (True,):
                    build(leaf, target.replace("burst(", child + "(", 1), existing)
            pg.execute(f"CREATE INDEX {name} ON {target}")
        else:
            # The event view also exposes frames. All the retained secondary
            # indexes belong to its original table, now called hot_event.
            if monthly:
                target = "hot_" + target
            build(name, target, state)
        print("built", name, flush=True)


def outdated(pg):
    return pg.execute(
        "SELECT EXISTS(SELECT FROM harvest_source WHERE loader<%s)", (LOADER,)
    ).fetchone()[0]


class _Names:
    """Small database lists, each name looked up once."""

    def __init__(self, pg):
        self.pg = pg
        self.known = {}

    def __call__(self, table, *values):
        if values[0] is None:
            return None
        key = (table, *values)
        if key not in self.known:
            columns = {
                "decoder": ("name", "version"),
                "protocol": ("name", "family"),
                "modulation": ("name",),
            }[table]
            given = values if table != "protocol" else values * 2
            where = " AND ".join(f"{c}=%s" for c in columns[: len(values)])
            query = f"SELECT id FROM {table} WHERE {where}"
            row = self.pg.execute(query, values).fetchone()
            if not row:
                row = self.pg.execute(
                    f"INSERT INTO {table}({','.join(columns)}) VALUES({','.join(['%s'] * len(columns))}) RETURNING id",
                    given,
                ).fetchone()
            self.known[key] = row[0]
        return self.known[key]


def _levels(group):
    value = (group or "").rpartition(":")[2]
    return int(value) if value.isdecimal() else None


def _bursts(pg, db, rid, names, versions):
    copied = 0
    with (
        closing(
            db.execute(f"""SELECT event_key,utc,sample_offset,frequency_hz,duration_s,width_hz,level_db,
            json_extract(fields,'$.snr_db'),deviation_hz,json_extract(fields,'$.occupied_hz'),
            json_extract(fields,'$.line_hz'),modulation,group_id,json_extract(fields,'$.timing'),
            coalesce(json_extract(fields,'$.decoder'),protocol),json_extract(fields,'$.decoder_version'),
            run,json_extract(fields,'$.facts') FROM heard WHERE NOT {SIGNAL}""")
        ) as rows,
        pg.cursor() as cur,
    ):
        # Names need the connection, which a COPY occupies.
        while chunk := rows.fetchmany(20000):
            ready = [
                (
                    key[:32],
                    utc,
                    at,
                    hz,
                    rid,
                    seconds,
                    width,
                    level,
                    snr,
                    deviation,
                    occupied,
                    line,
                    names("decoder", decoder, version or versions[run]),
                    names("modulation", modulation),
                    _levels(group),
                    timing != "energy",
                    facts if facts and facts != "{}" else None,
                )
                for (
                    key,
                    utc,
                    at,
                    hz,
                    seconds,
                    width,
                    level,
                    snr,
                    deviation,
                    occupied,
                    line,
                    modulation,
                    group,
                    timing,
                    decoder,
                    version,
                    run,
                    facts,
                ) in chunk
            ]
            with (
                cur.copy("""COPY burst(uid,t,sample_start,freq_hz,recording_id,seconds,bandwidth_hz,
                level_db,snr_db,deviation_hz,occupied_hz,line_hz,decoder_id,modulation_id,levels,empty,detail) FROM STDIN""") as copy
            ):
                for row in ready:
                    copy.write_row(row)
            copied += len(ready)
    return copied


def _paths(db, schema, rid):
    """Harvest tables name the metadata file. The recording names its data file."""
    paths = [p for (p,) in db.execute(f"SELECT DISTINCT path FROM {schema}.work")]
    if db.execute(f"SELECT count(*) FROM {schema}.recordings").fetchone()[0] == 1:
        return paths
    [(data, location)] = db.execute(
        f"""SELECT r.path,i.location FROM {schema}.recordings r
        LEFT JOIN {schema}.recording_identity i ON i.recording=r.id WHERE r.id=?""",
        (rid,),
    )
    data = Path(location or data)
    stamps = dict(db.execute(f"SELECT path,stamp FROM {schema}.indexed_input"))
    return [
        p
        for p in paths
        if (
            Path(p).parent / json.loads(stamps[p])[1] == data
            if p in stamps
            else Path(p).with_suffix("") == data.with_suffix("")
        )
    ]


def _coverage(pg, db, source, rid, names, setup):
    schema, local, chosen = source
    tables = {
        name
        for (name,) in db.execute(f"SELECT name FROM {schema}.sqlite_schema WHERE type='table'")
    }
    if "work" not in tables:
        return
    generations = {
        (hz, decoder): number
        for hz, decoder, number in db.execute(
            f"SELECT frequency_hz,decoder,max(generation) FROM {schema}.decoder_passes WHERE recording=? GROUP BY 1,2",
            (local,),
        )
    }

    def grouped(path, table, keys, totals):
        # Each source row is already a total. A later replay of saved windows adds rows of its
        # own for the same minutes, and work and result still describe the direct read.
        if table not in tables:
            return {}
        size = keys.count(",") + 1
        query = f"""SELECT {keys},{totals} FROM {schema}.{table}
            WHERE path=? AND from_cache=0 GROUP BY {keys}"""
        return {tuple(row[:size]): tuple(row[size:]) for row in db.execute(query, (path,))}

    readings, minutes, levels, protected = [], [], {}, set()
    for path in _paths(db, schema, local):
        refused = grouped(path, "amateur_rejections", "hz,width,decoder", "sum(attempts)")
        checks = grouped(
            path, "packet_checks", "hz,width,decoder,minute", "sum(passed),sum(failed)"
        )
        decoders = {}
        for hz, width, name, version, settings in db.execute(
            f"SELECT hz,width,decoder,version,settings FROM {schema}.work WHERE path=? AND state='done'",
            (path,),
        ):
            if chosen is not None and name not in chosen:
                continue
            config = json.loads(settings)
            decoder = names("decoder", name, config.pop("build", None) or str(version))
            decoders[hz, width, name] = decoder
            readings.append(
                (
                    rid,
                    hz,
                    width,
                    decoder,
                    generations.get((hz, name), version),
                    config.pop("admission_reason", None),
                    refused.get((hz, width, name), (0,))[0],
                )
            )
            setup.setdefault("harvest", config)
        for row in db.execute(
            # The writer starts a peak at -100, so that value means no window was measured.
            f"""SELECT hz,width,decoder,minute,state,certainty,protocol,sampled,visits,
            nullif(peak_db,-100),checked_words,frames FROM {schema}.result WHERE path=?""",
            (path,),
        ):
            hz, width, name, minute, state, certainty, protocol, sampled, *counts = row
            if (hz, width, name) in decoders:
                minutes.append(
                    (
                        rid,
                        hz,
                        width,
                        decoders[hz, width, name],
                        minute,
                        state,
                        certainty,
                        names("protocol", protocol or None),
                        bool(sampled),
                        *counts,
                        *checks.get((hz, width, name, minute), (None, None)),
                    )
                )
        if "intervals" in tables:
            for hz, width, cut in db.execute(
                f"SELECT hz,width,cut FROM {schema}.intervals WHERE path=? ORDER BY hz,width,sample_offset",
                (path,),
            ):
                cut = json.loads(cut)
                levels.setdefault((hz, width), []).append(
                    [
                        None if cut.get(k) is None else float(cut[k])
                        for k in ("start", "stop", "noise", "mean", "peak")
                    ]
                )
            for (meta,) in db.execute(
                f"SELECT meta FROM {schema}.intervals WHERE path=? LIMIT 1", (path,)
            ):
                setup.setdefault("capture", json.loads(meta))
        if "metadata_only" in tables:
            protected.update(
                map(
                    tuple,
                    db.execute(
                        f"SELECT hz,width,first,stop FROM {schema}.metadata_only WHERE path=?",
                        (path,),
                    ),
                )
            )
    yield "reading", readings
    yield "reading_minute", minutes
    yield (
        "channel_level",
        [(rid, *key, *map(list, zip(*rows, strict=True))) for key, rows in levels.items()],
    )
    yield "metadata_range", [(rid, *row) for row in sorted(protected)]


def clip_parent(pg, path):
    """The source named by a catalogued clip path, including after a release move."""
    match = re.search(
        r"/([0-9a-f]{64})/([1-9][0-9]*)/[0-9]+/clips/[0-9a-f]{64}\.sigmf-data\.zst$", path
    )
    if not match:
        return None
    plan, ordinal = match.groups()
    if pg.execute("SELECT to_regclass('radio.harvest_move')").fetchone()[0]:
        root = pg.execute(
            f"SELECT original FROM ({move_schema.ACCEPTED_ROOTS}) roots WHERE plan=%s", (plan,)
        ).fetchone()
        if root:
            plan = root[0]
    owner = hashlib.sha256(f"recording:{plan}:{ordinal}".encode()).hexdigest()
    found = pg.execute(
        "SELECT recording_id FROM harvest_source WHERE source=%s", (owner,)
    ).fetchone()
    return found[0] if found else None


def repeats(pg, parent):
    """Leave a repeat with its original before making any typed rows or counting it.

    The event key includes the recording. Compare the other parts of that key on
    the absolute clock, allowing the packet slicer's phase tolerance. Unknown
    energy can come from different readers. Different pages in a frame have
    different event indices, even when they share text and an onset. A packet that
    the clip completes is no repeat of the header alone, though their raw bytes agree.
    """
    return pg.execute(
        """WITH repeated AS (
        DELETE FROM incoming i WHERE EXISTS (
            SELECT FROM event e JOIN protocol p ON p.id=e.protocol_id
            JOIN decoder d ON d.id=e.decoder_id
            WHERE e.recording_id=%s AND e.freq_hz=i.hz AND e.kind=i.kind AND p.name=i.protocol
              AND (p.name='unknown' OR d.name=i.reader)
              AND e.t>i.t-interval '4 milliseconds' AND e.t<i.t+interval '4 milliseconds'
              AND e.fields->'event_index' IS NOT DISTINCT FROM i.f->'event_index'
              AND e.checked=(CASE i.v->>'passed' WHEN '1' THEN 'passed' WHEN '0' THEN 'failed'
                    ELSE 'none' END)::check_state
              AND e.raw IS NOT DISTINCT FROM decode(i.v->>'raw','hex')
              AND e.fields->'decoded'->>'text' IS NOT DISTINCT FROM i.f->'decoded'->>'text'
              AND e.fields->'decoded'->>'address' IS NOT DISTINCT FROM i.f->'decoded'->>'address'
              AND (e.fields->'decoded'->>'message_check' IS NOT NULL
                   OR i.f->'decoded'->>'message_check' IS NULL)
              AND e.fields->>'slot' IS NOT DISTINCT FROM i.f->>'slot'
              AND e.fields->>'source' IS NOT DISTINCT FROM i.f->>'source'
              AND e.fields->>'destination' IS NOT DISTINCT FROM i.f->>'destination'
              AND e.encrypted=coalesce((i.v->>'encrypted')::boolean,false)
              AND (i.kind<>'signal' OR abs(extract(epoch FROM e.t-i.t))<
                   least(e.seconds,(i.v->>'duration_s')::real)/2))
        RETURNING kind)
        SELECT count(*) FILTER(WHERE kind='call'),count(*) FILTER(WHERE kind IN ('message','frame')),
            count(*) FILTER(WHERE kind='signal') FROM repeated""",
        (parent,),
    ).fetchone()


_COLUMNS = {
    "reading": "recording_id,freq_hz,width_hz,decoder_id,generation,reason,refused",
    "reading_minute": "recording_id,freq_hz,width_hz,decoder_id,minute,state,certainty,protocol_id,sampled,visits,peak_db,checked_words,frames,passed,failed",
    "channel_level": "recording_id,freq_hz,width_hz,first_s,last_s,noise,mean,peak",
    "metadata_range": "recording_id,freq_hz,width_hz,first,stop",
}


def coverage(pg, db, source, rid, names, setup):
    """Reuse the writer's staging tables across sealed sources and recording commits."""
    for table, rows in _coverage(pg, db, source, rid, names, setup):
        if rows:
            columns = _COLUMNS[table]
            stage = f"arriving_{table}"
            with pg.cursor() as cur:
                if (
                    cur.execute("SELECT to_regclass(%s)", ("pg_temp." + stage,)).fetchone()[0]
                    is None
                ):
                    cur.execute(f"CREATE TEMP TABLE {stage} (LIKE {table})")
                else:
                    cur.execute(f"TRUNCATE pg_temp.{stage}")
                with cur.copy(f"COPY pg_temp.{stage}({columns}) FROM STDIN") as copy:
                    for row in rows:
                        copy.write_row(row)
                cur.execute(
                    f"INSERT INTO {table}({columns}) SELECT {columns} FROM pg_temp.{stage} ON CONFLICT DO NOTHING"
                )


def load(pg, db, sources, rid, versions, sidecars=None, *, parent=None, repeated=None):
    """Replace every row this module owns for one recording, then its counts."""
    for table in ("burst", "reading", "channel_level", "metadata_range"):
        pg.execute(f"DELETE FROM {table} WHERE recording_id=%s", (rid,))
    names = _Names(pg)
    setup = dict(sidecars or {})
    copied = _bursts(pg, db, rid, names, versions)
    if parent is not None:
        assert repeated is not None
        calls, messages, signals = repeated
        signals += pg.execute(
            """DELETE FROM burst b WHERE b.recording_id=%s AND EXISTS (
            SELECT FROM burst p WHERE p.recording_id=%s AND p.freq_hz=b.freq_hz AND p.empty=b.empty
              AND p.t>b.t-interval '4 milliseconds' AND p.t<b.t+interval '4 milliseconds'
              AND abs(extract(epoch FROM p.t-b.t))<least(p.seconds,b.seconds)/2)""",
            (rid, parent),
        ).rowcount
        setup["clip_repeats"] = [calls, messages, signals]
    for source in sources:
        coverage(pg, db, source, rid, names, setup)
    pg.execute("UPDATE recording SET setup=%s WHERE id=%s", (json.dumps(setup), rid))
    _summarise(pg, rid)
    return copied


def _summarise(pg, rid):
    """Refresh only the hours this recording touches, before and after the change."""
    hours = {
        h
        for (h,) in pg.execute("SELECT hour FROM recording_activity WHERE recording_id=%s", (rid,))
    }
    pg.execute("DELETE FROM recording_activity WHERE recording_id=%s", (rid,))
    hours.update(
        h
        for (h,) in pg.execute(
            """INSERT INTO recording_activity(recording_id,hour,freq_hz,protocol_id,kind,encrypted,checked,events,seconds,first_t,last_t,best_snr_db)
        SELECT recording_id,date_trunc('hour',t),freq_hz,coalesce(protocol_id,0),kind,encrypted,checked,
         count(*),coalesce(sum(seconds::float8),0),min(t),max(t),max(snr_db)
        FROM event WHERE recording_id=%s GROUP BY 1,2,3,4,5,6,7 RETURNING hour""",
            (rid,),
        )
    )
    pg.execute("DELETE FROM burst_activity WHERE recording_id=%s", (rid,))
    pg.execute(
        """INSERT INTO burst_activity(recording_id,hour,freq_hz,bursts,empty,seconds,best_snr_db) SELECT recording_id,date_trunc('hour',t),freq_hz,
        count(*) FILTER(WHERE NOT empty),count(*) FILTER(WHERE empty),
        coalesce(sum(seconds::float8) FILTER(WHERE NOT empty),0),max(snr_db) FILTER(WHERE NOT empty)
        FROM burst WHERE recording_id=%s GROUP BY 1,2,3""",
        (rid,),
    )
    rollup(pg, sorted(hours))


def rollup(pg, hours=None):
    """Rebuild hourly totals from the small per-recording counts, for some hours or for all."""
    if hours is None:
        pg.execute("DELETE FROM activity_hour")
        pg.execute(ACTIVITY.format(""))
    elif hours:
        pg.execute("DELETE FROM activity_hour WHERE hour=ANY(%s::timestamptz[])", (hours,))
        pg.execute(ACTIVITY.format("WHERE hour=ANY(%s::timestamptz[])"), (hours,))
