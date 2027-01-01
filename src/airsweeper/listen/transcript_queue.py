"""Offline transcription work derived from the current calls and their model readings."""

import hashlib
import json
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime

from airsweeper import listen_automatic, listen_transcripts
from airsweeper.listen.speech_backend import MAX_ATTEMPTS, PERMANENT, TEXT_REJECTED
from airsweeper.listen_automatic import Automatic
from airsweeper.listen_cohere import MODELS
from airsweeper.viewer import content
from airsweeper.viewer.files import ANALOGUE, AUDIBLE

_AIR = ("airband-am", "military-am")
_PARAMS = {
    "air": list(_AIR),
    "audible": sorted(AUDIBLE),
    "analogue": sorted(ANALOGUE),
    "general": Automatic.model,
    "attempts": MAX_ATTEMPTS,
    "permanent": list(PERMANENT),
    "text_rejected": TEXT_REJECTED,
}

# Per-input history lives beside the attempt, not in the failure code. Check one
# version when selecting for a worker, and all registered versions for shared totals.
# The version column also covers registrations made by the earlier single-backend worker.
_REJECTED_VERSIONS = """coalesce(t.settings->'rejected_versions',
    CASE WHEN t.failure=%(text_rejected)s THEN jsonb_build_array(t.version) ELSE '[]'::jsonb END)"""
VERSION_REJECTED = f"""{_REJECTED_VERSIONS} ?& coalesce(%(versions)s::text[],
    nullif(array_remove(ARRAY[
        CASE WHEN m.source='openvino' THEN m.version ELSE m.settings->>'openvino' END,
        CASE WHEN m.source='nvidia' THEN m.version ELSE m.settings->>'nvidia' END],NULL),ARRAY[]::text[]),
    ARRAY[t.version])"""


@dataclass(frozen=True)
class Job:
    """One clear reception to read or to use as the source of a missing copy."""

    key: str
    model: str
    mp3: str
    protocol: str
    reference: str | None = None
    reuse: bool = False
    recording: str = ""
    event: int = 0
    attempts: int = 0
    missing: list[int] = field(default_factory=list, compare=False, repr=False)
    locks: tuple[int, ...] = field(default=(), repr=False)
    historical: bool = False
    version: str | None = None


def register(pg, version: str, general: str = Automatic.model, backend: str = "openvino"):
    """Make call_transcript show waiting only for the model which will read each call."""
    with pg.transaction():
        pg.execute("SELECT pg_advisory_xact_lock(119323301)")
        for model, protocols in (
            ("atc-whisper", list(_AIR)),
            (general, sorted(AUDIBLE.difference(_AIR))),
        ):
            # Earlier Intel workers only wrote the version column. Keep that
            # route visible to old readers regardless of worker start order.
            previous = pg.execute(
                """SELECT source,version,settings FROM transcript_model
                WHERE model=%s AND source IN ('openvino','nvidia','speech')""",
                (model,),
            ).fetchone()
            versions = {}
            if previous:
                source, registered, versions = previous
                if source != "speech":
                    versions[source] = registered
            if backend != "nvidia" or model != "atc-whisper":
                versions[backend] = version
            # NVIDIA alone still advertises waiting ATC work, not a CUDA reading.
            source = next((name for name in ("openvino", "nvidia") if name in versions), "speech")
            pg.execute(
                """INSERT INTO transcript_model AS m VALUES(%s,%s,%s,%s,now(),%s)
                ON CONFLICT(model) DO UPDATE SET version=excluded.version,protocols=excluded.protocols,
                settings=excluded.settings,run_started=excluded.run_started,source=excluded.source
                WHERE (m.version,m.protocols,m.settings,m.source) IS DISTINCT FROM
                      (excluded.version,excluded.protocols,excluded.settings,excluded.source)""",
                (model, versions.get(source, "shared"), protocols, json.dumps(versions), source),
            )


def _queue(pg, *, single=False):
    # Say that a call's event is a call. PostgreSQL otherwise reads every frame of the event view to join it by id.
    # Fresh calls must wait for grouping, rather than queue each tuning. Accepted
    # historical calls never get members, so let them queue as standalone jobs.
    grouped, choices = pg.execute("""SELECT to_regclass('radio.conversation_members') IS NOT NULL,
        EXISTS(SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='viewer' AND c.relname='reception_choice'
        AND has_schema_privilege(n.oid,'USAGE') AND has_table_privilege(c.oid,'SELECT'))""").fetchone()
    members = (
        "conversation_members"
        if grouped
        else "(SELECT NULL::bigint call,NULL::bigint copy_of WHERE false)"
    )
    historical = "c.historical_reason='accepted_without_observations'"
    join = "LEFT JOIN" if grouped else "JOIN"
    standalone = f"OR {historical}" if grouped else ""
    # There is no index on copy_of. Use the ordinal index for the copy set and
    # the event id itself for a standalone call, including on claim and save.
    scope = ""
    if single and grouped:
        scope = """AND c.event_id IN (SELECT %(event)s::bigint UNION ALL
            SELECT x.call FROM conversation_members m JOIN conversation_members x
            ON x.conversation=m.conversation AND coalesce(x.copy_of,x.call)=coalesce(m.copy_of,m.call)
            WHERE m.call=%(event)s)"""
    # As in viewer.receptions, a choice applies only to the exact set, before dropping bad audio.
    choice = ""
    unit, preferred = "original", "id=original"
    if grouped and choices:
        choice = "LEFT JOIN viewer.reception_choice d USING(members)"
        unit = "CASE WHEN d.members IS NOT NULL AND d.preferred IS NULL THEN id ELSE original END"
        preferred = "coalesce(d.preferred=ref,id=original)"
    # The event flag collapses unknown to false on import. Historical digital
    # voice needs an explicit clear verdict. Analogue readers leave it unset.
    uncertain = """c.historical_reason IS NOT NULL AND (e.encrypted IS NOT FALSE OR NOT coalesce(
        e.fields->'encrypted'='false'::jsonb OR (p.name=ANY(%(analogue)s)
            AND coalesce(e.fields->'encrypted','null'::jsonb)='null'::jsonb),false))"""
    return f"""WITH linked AS (
        SELECT e.id,e.event_key AS key,coalesce(m.copy_of,e.id) AS original,
            e.event_key||r.uid::text AS ref,c.mp3,m.call IS NULL AS historical,
            CASE WHEN p.name=ANY(%(air)s) THEN 'atc-whisper'
                ELSE %(general)s END AS model,
            e.kind='call' AND p.name=ANY(%(audible)s) AND c.status='audio'
                AND right(c.mp3,4)='.mp3' AS allowed
        FROM call c JOIN event e ON e.id=c.event_id AND e.kind='call'
        JOIN recording r ON r.id=e.recording_id
        LEFT JOIN protocol p ON p.id=e.protocol_id
        {join} {members} m ON m.call=e.id AND c.historical_reason IS NULL
        WHERE (m.call IS NOT NULL {standalone}) {scope}),
    clear AS (
        SELECT original,array_agg(ref ORDER BY ref) AS members FROM linked l
        LEFT JOIN (SELECT e.event_key FROM event e JOIN call c ON c.event_id=e.id
            LEFT JOIN protocol p ON p.id=e.protocol_id
            WHERE e.kind='call' AND e.event_key IN (SELECT key FROM linked)
            GROUP BY e.event_key HAVING bool_or({content.ENCRYPTED} OR c.restricted OR ({uncertain}))
                OR count(DISTINCT c.mp3)>1
        ) blocked ON blocked.event_key=l.key
        GROUP BY original HAVING count(blocked.event_key)=0),
    eligible AS (
        SELECT id,key,model,mp3,historical,{unit} AS unit,{preferred} AS preferred
        FROM linked JOIN clear USING(original) {choice}
        WHERE allowed AND (%(model)s::text IS NULL OR model=%(model)s)),
    held AS (
        SELECT a.id,a.key,a.model,a.unit,a.preferred,a.historical,t.digest,t.settings->>'copy_of' AS parent,
            t.settings->>'source_digest' AS source_digest,coalesce(t.state<>'failed',false) AS success,
            CASE WHEN t.state='failed' AND t.failure<>%(text_rejected)s THEN t.attempts ELSE 0 END AS attempts,
            coalesce(t.state='failed' AND (t.failure=ANY(%(permanent)s) OR {VERSION_REJECTED}),false) AS rejected
        FROM eligible a LEFT JOIN transcript t ON t.event_key=a.key AND t.model=a.model
            AND (t.settings->>'audio' IS NULL OR
                 t.settings->>'audio'=encode(sha256(convert_to(a.mp3,'UTF8')),'hex'))
        LEFT JOIN transcript_model m ON m.model=a.model),
    readings AS (
        -- A set, not a self-join: PostgreSQL expects one held row, so it would compare every pair.
        SELECT h.*,h.success AND (h.parent IS NULL OR coalesce((h.unit,h.model,h.parent,h.source_digest)
            IN (SELECT unit,model,key,digest FROM held WHERE success AND parent IS NULL),false)) AS done
        FROM held h),
    work AS (
        SELECT model,unit,bool_and(historical) AS historical,
            (array_agg(id ORDER BY (done AND parent IS NULL) DESC,preferred DESC,id))[1] AS leader,
            bool_or(done) AS reuse,max(attempts) AS attempts,
            (array_agg(rejected ORDER BY preferred DESC,id))[1]
                OR max(attempts)>=%(attempts)s AS exhausted,
            array_agg(id) FILTER (WHERE NOT done) AS missing,
            array_agg(hashtext(key) ORDER BY id) AS locks
        FROM readings GROUP BY model,unit)"""


def count(pg, general: str = Automatic.model) -> tuple[int, int, int]:
    """Count distinct complete, waiting and exhausted transmissions across both models."""
    return pg.execute(
        _queue(pg)
        + """SELECT count(*) FILTER (WHERE missing IS NULL),
        count(*) FILTER (WHERE missing IS NOT NULL AND (reuse OR NOT exhausted)),
        count(*) FILTER (WHERE NOT reuse AND exhausted) FROM work""",
        {**_PARAMS, "model": None, "general": general, "versions": None},
    ).fetchone()


def _jobs(pg, model, limit, check, event=None, version=None):
    where = "reuse" if check else "missing IS NOT NULL AND (reuse OR NOT exhausted)"
    if event is not None:
        where += " AND leader=%(event)s"
    sql = (
        _queue(pg, single=event is not None)
        + f"""
        SELECT e.event_key,w.model,c.mp3,p.name,CASE WHEN %(check)s THEN coalesce(t.text,'') END,
            w.reuse AND NOT %(check)s,r.uid,w.leader,w.attempts,w.missing,w.locks,w.historical
        FROM (SELECT * FROM work WHERE {where} ORDER BY historical,leader LIMIT %(limit)s) w
        -- OFFSET 0 keeps one lookup by id for each job, not a read of every call.
        CROSS JOIN LATERAL (SELECT id,event_key,recording_id,protocol_id FROM event
            WHERE id=w.leader AND kind='call' OFFSET 0) e JOIN recording r ON r.id=e.recording_id
        JOIN call c ON c.event_id=e.id JOIN protocol p ON p.id=e.protocol_id
        LEFT JOIN transcript t ON t.event_key=e.event_key AND t.model=w.model
        ORDER BY w.historical,w.leader"""
    )
    params = {
        **_PARAMS,
        "model": model,
        "limit": limit,
        "check": check,
        "event": event,
        "versions": [version] if version is not None else None,
    }
    if model in MODELS:
        params["general"] = model
    return [
        Job(
            key,
            model,
            mp3,
            protocol,
            ref,
            reuse,
            recording.hex,
            leader,
            tries,
            missing or [],
            tuple(locks),
            historical,
            version,
        )
        for key, model, mp3, protocol, ref, reuse, recording, leader, tries, missing, locks, historical in pg.execute(
            sql, params
        )
    ]


def pending(
    pg, model: str, limit: int, *, check: bool = False, version: str | None = None
) -> list[Job]:
    """Return work for one version, or any registered version by default.

    A check reads existing answers without queuing copies.
    """
    return _jobs(pg, model, limit, check, version=version)


@contextmanager
def claim(pg, job: Job, seconds: int):
    """Lease every reception to this dedicated autocommit session for one inference.

    PostgreSQL owns both the claim and the deadline. A stopped process loses its
    session, so it cannot send a late save. No idle transaction or durable queue
    survives a restart or a restore. Hash collisions only defer unrelated work.
    """
    if not pg.autocommit or not job.locks or seconds < 1:
        raise ValueError("expected a dedicated worker session and a positive timeout")
    previous = pg.execute("SHOW idle_session_timeout").fetchone()[0]
    pg.execute("SELECT set_config('idle_session_timeout',%s,false)", (f"{seconds}s",))
    acquired = []
    try:
        acquired = [
            key
            for key, ok in pg.execute(
                "SELECT k,pg_try_advisory_lock(119323305,k) FROM unnest(%s::integer[]) k",
                (list(job.locks),),
            )
            if ok
        ]
        # The candidate list can predate another worker's commit or a regroup.
        yield len(acquired) == len(job.locks) and _jobs(
            pg, job.model, 1, False, job.event, job.version
        ) == [job]
    finally:
        if not pg.closed:
            pg.execute(
                "SELECT pg_advisory_unlock(119323305,k) FROM unnest(%s::integer[]) k", (acquired,)
            )
            pg.execute("SELECT set_config('idle_session_timeout',%s,false)", (previous,))


def save(
    pg,
    job: Job,
    version: str,
    text: str | None,
    segments: list[dict],
    failure: str | None,
    *,
    backend: str = "openvino",
) -> bool:
    """Commit only a still-current answer. A job marked reuse needs no model output."""
    with pg.transaction():
        pg.execute("SELECT pg_advisory_xact_lock(119323301)")
        current = _jobs(pg, job.model, 1, False, job.event, job.version)
        if not current or current[0] != job:
            return False
        # The same transaction writes the original and each searchable copy. Only
        # the source records a failure so a replacement starts with a fresh budget.
        if not job.reuse:
            audio = hashlib.sha256(job.mp3.encode()).hexdigest()
            settings: dict[str, str | list[str]] = {"audio": audio, "backend": backend}
            if failure is not None:
                prior = pg.execute(
                    f"""SELECT {_REJECTED_VERSIONS} FROM transcript t
                    WHERE t.event_key=%(key)s AND t.model=%(model)s AND t.state='failed'
                        AND t.settings->>'audio'=%(audio)s""",
                    {
                        "key": job.key,
                        "model": job.model,
                        "audio": audio,
                        "text_rejected": TEXT_REJECTED,
                    },
                ).fetchone()
                rejected: set[str] = set(prior[0] if prior else ())
                if failure == TEXT_REJECTED:
                    rejected.add(version)
                if rejected:
                    settings["rejected_versions"] = sorted(rejected)
            text, lang, parts, score = listen_automatic._result(text, segments, "en")
            row = listen_transcripts.reading(
                job.key,
                job.model,
                version,
                text,
                lang,
                parts,
                score,
                failure,
                job.attempts + 1,
                int(job.model in MODELS),
                settings,
                datetime.now(UTC),
                backend,
            )
            listen_transcripts.write(pg, row)
            if failure is not None:
                return True
        copies = [i for i in current[0].missing if i != job.event]
        if copies:
            version, text, lang, parts, score, tries, priority, settings, started, digest = (
                pg.execute(
                    """SELECT version,text,language,segments,score,attempts,priority,settings,run_started,digest
                FROM transcript WHERE event_key=%s AND model=%s""",
                    (job.key, job.model),
                ).fetchone()
            )
            for key, audio in pg.execute(
                """SELECT e.event_key,encode(sha256(convert_to(c.mp3,'UTF8')),'hex')
                FROM call c JOIN event e ON e.id=c.event_id AND e.kind='call'
                WHERE c.event_id=ANY(%s) AND e.event_key<>%s""",
                (copies, job.key),
            ):
                link = {**settings, "audio": audio, "copy_of": job.key, "source_digest": digest}
                row = listen_transcripts.reading(
                    key,
                    job.model,
                    version,
                    text,
                    lang,
                    json.dumps(parts),
                    score,
                    None,
                    tries,
                    priority,
                    link,
                    started,
                    "nvidia" if settings.get("backend") == "nvidia" else "openvino",
                )
                listen_transcripts.write(pg, row)
        return True
