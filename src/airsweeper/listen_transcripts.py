"""Copy each speech model's readings of clear calls into the search database.

The text is automatic and unverified. Scores are kept as each model gave them and decide nothing here.
"""

import hashlib
import json
import math
import re
from datetime import UTC, datetime
from pathlib import Path

COLUMNS = (
    "event_key,model,version,state,text,language,segments,score,failure,attempts,priority,settings,"
    "run_started,source,digest"
)
_UPDATES = ",".join(f"{c}=excluded.{c}" for c in COLUMNS.split(",")[2:])


def initialise(pg):
    """Add the tables. The caller holds the loader lock in a transaction."""
    if pg.execute("SELECT to_regclass('radio.transcript')").fetchone()[0] is None:
        pg.execute("SET LOCAL lock_timeout='10s'")  # a long query must not queue others behind us
        pg.execute(Path(__file__).with_suffix(".sql").read_text(), prepare=False)


def _clean(text):
    """PostgreSQL refuses a null character or half a surrogate pair, so one would block every row."""
    return text.replace("\0", "").encode("utf-8", "replace").decode()


def _segments(raw):
    """Keep the known, finite values. A bad list loses its times, not the text."""
    try:
        parts = [
            {
                "start": float(s["start"]),
                "end": float(s["end"]),
                "text": _clean(s["text"]),
                "confidence": None if s.get("confidence") is None else float(s["confidence"]),
            }
            for s in json.loads(raw)
        ]
    except ValueError, TypeError, KeyError, AttributeError:
        return []
    numbers = [n for s in parts for n in (s["start"], s["end"], s["confidence"]) if n is not None]
    return parts if all(map(math.isfinite, numbers)) else []


def _settings(raw, model):
    """The settings that shape a reading. Paths and addresses count only through a digest."""
    config = json.loads(raw)
    airband = config.pop("airband", None) or {}
    if airband.get("model") == model:
        config, names = airband, ("protocols",)
    else:
        names = ("batch_size",)
    kept = {name: config[name] for name in names if name in config}
    digest = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()[:16]
    return {**kept, "digest": digest}


def _time(seconds):
    return datetime.fromtimestamp(seconds, UTC)


def reading(
    key,
    model,
    version,
    text,
    language,
    segments,
    score,
    failure,
    attempts,
    priority,
    settings,
    started,
    source,
):
    """Prepare a reading for the search copy, including its content digest."""
    text = _clean(text or "").strip()
    done = bool(text) and failure is None
    row = (
        key,
        _clean(model),
        _clean(version),
        "failed" if failure is not None else "done" if done else "no speech",
        text if done else None,
        _clean(language) if language and failure is None else None,
        json.dumps(_segments(segments) if done else []),
        score if done else None,
        None if failure is None else _clean(failure),
        attempts,
        priority,
        json.dumps(settings),
        started,
        source,
    )
    digest = hashlib.sha256(json.dumps(row, default=str).encode()).hexdigest()
    return (*row, digest)


def write(pg, row):
    """Write one reading after the caller has checked its currency under the loader lock."""
    values = ",".join(["%s"] * len(row))
    pg.execute(
        f"""INSERT INTO transcript({COLUMNS}) VALUES({values})
        ON CONFLICT(event_key,model) DO UPDATE SET {_UPDATES},loaded=now()""",
        row,
    )


def _readings(db, schemas, source):
    """One reading per call and model: the newest run's, except that a failure never hides a reading."""
    found = {}
    for schema in schemas:
        rows = db.execute(f"""SELECT c.event_key,a.model,a.version,a.text,a.language,a.segments,a.quality,
            a.failure,a.attempts,a.priority,unixepoch(r.started),r.settings
            FROM {schema}.automatic_transcripts a JOIN {schema}.calls c ON c.id=a.call
            JOIN {schema}.runs r ON r.id=a.run WHERE c.encrypted=0
            AND c.event_key IN (SELECT event_key FROM calls WHERE encrypted=0)
            ORDER BY a.failure IS NULL,a.run,a.version""")
        for key, model, version, text, language, segments, score, failure, *rest in rows:
            attempts, priority, started, settings = rest
            if not re.fullmatch("[0-9a-f]{64}", key):
                raise ValueError("invalid call key")
            row = reading(
                key,
                model,
                version,
                text,
                language,
                segments,
                score,
                failure,
                attempts,
                priority,
                _settings(settings, model),
                _time(started),
                source,
            )
            found[row[:2]] = row
    return found


def _models(pg, db, source):
    """Record which models the latest transcription run was set to use, and for which types."""
    from airsweeper.listen_automatic import Automatic

    rows = []
    latest = db.execute("""SELECT unixepoch(started),settings FROM runs
        WHERE program='transcribe' AND json_type(settings,'$.airband')='object'
        ORDER BY id DESC LIMIT 1""").fetchone()
    if latest and (config := json.loads(latest[1])).get("airband"):
        airband = config["airband"]
        for model, version, protocols in (
            (config.get("model", Automatic.model), config["version"], None),
            (airband["model"], airband["version"], list(airband["protocols"])),
        ):
            settings = _settings(latest[1], model)
            rows.append((model, version, protocols, settings, _time(latest[0]), source))
    kept = pg.execute(
        """SELECT model,version,protocols,settings,run_started,source FROM transcript_model
        WHERE source=%s ORDER BY model""",
        (source,),
    ).fetchall()
    if kept == sorted(rows, key=lambda row: row[0]):
        return
    pg.execute("DELETE FROM transcript_model WHERE source=%s", (source,))
    for model, version, protocols, settings, started, _ in rows:
        pg.execute(
            """INSERT INTO transcript_model AS m(model,version,protocols,settings,run_started,source) VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(model) DO UPDATE
            SET version=excluded.version,protocols=excluded.protocols,settings=excluded.settings,
            run_started=excluded.run_started,source=excluded.source
            WHERE (excluded.run_started,excluded.source)>(m.run_started,m.source)""",
            (model, version, protocols, json.dumps(settings), started, source),
        )


def load(pg, db, source, *, schemas=("main",), whole=False):
    """Bring this source's readings up to date and return how many were read, written and withdrawn.

    A reading goes when its source still has the call but no longer that reading, for example because
    the audio changed. A call that the source no longer has keeps its readings, unless the source is
    the whole truth about its calls. The caller holds the loader lock in a transaction, so a call
    cannot arrive unseen between this and its trigger.
    """
    schemas = [
        s
        for s in schemas
        if db.execute(
            f"SELECT 1 FROM {s}.sqlite_schema WHERE type='table' AND name='automatic_transcripts'"
        ).fetchone()
    ]
    if not schemas and not whole:
        return 0, 0, 0
    found = _readings(db, schemas, source)
    _models(pg, db, source)
    held = {
        (key, model): digest
        for key, model, digest in pg.execute(
            "SELECT event_key,model,digest FROM transcript WHERE source=%s", (source,)
        )
    }
    calls = {key for (key,) in db.execute("SELECT event_key FROM calls")} if held else set()
    gone = [pair for pair in held if pair not in found and (whole or pair[0] in calls)]
    withdrawn = written = 0
    if gone:
        withdrawn = pg.execute(
            """DELETE FROM transcript t USING unnest(%s::text[],%s::text[]) AS g(key,model)
            WHERE t.event_key=g.key AND t.model=g.model AND t.source=%s""",
            (*map(list, zip(*gone, strict=True)), source),
        ).rowcount
    changed = [row for pair, row in found.items() if held.get(pair) != row[-1]]
    if changed:
        if pg.execute("SELECT to_regclass('pg_temp.heard_text')").fetchone()[0] is None:
            pg.execute("CREATE TEMP TABLE heard_text (LIKE transcript INCLUDING DEFAULTS)")
        else:
            pg.execute("TRUNCATE pg_temp.heard_text")
        with pg.cursor().copy(f"COPY heard_text({COLUMNS}) FROM STDIN") as copy:
            for row in changed:
                copy.write_row(row)
        # Two sources can hold one call. A reading beats a failure, then the newer run wins.
        # The database refuses encrypted calls itself. Leaving them out here keeps a repeat load idle.
        written = pg.execute(
            f"""INSERT INTO transcript AS t({COLUMNS}) SELECT {COLUMNS} FROM heard_text h
            WHERE NOT EXISTS(SELECT FROM event e WHERE e.event_key=h.event_key
             AND e.uid=left(h.event_key,32)::uuid AND e.kind='call' AND e.encrypted)
            ON CONFLICT(event_key,model) DO UPDATE SET {_UPDATES},loaded=now()
            WHERE t.source=excluded.source OR (excluded.state<>'failed',excluded.run_started,excluded.source)
            >(t.state<>'failed',t.run_started,t.source)"""
        ).rowcount
    return len(found), written, withdrawn
