"""Read shared speech work, independently of the search and embedding indexes."""

import math
from dataclasses import dataclass
from typing import Any, Literal, LiteralString, NamedTuple, cast
from uuid import UUID, uuid4

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from airsweeper.listen.speech_backend import MAX_ATTEMPTS, PERMANENT
from airsweeper.listen_cohere import MODELS
from airsweeper.viewer import content, refresh
from airsweeper.viewer.files import ANALOGUE, AUDIBLE
from airsweeper.viewer.paging import stamp

# A copy or a conflicting event key can be on another recording. Never report
# totals from a truncated set, even if its rows happen to fit the selected model.
_CALL_LIMIT = 1000
_AIR = ("airband-am", "military-am")
SOURCES = (
    "radio.transcript_model",
    "radio.transcript",
    "radio.conversation_members",
    "viewer.reception_choice",
)
ARCHIVE_TOTAL = "viewer_derived.archive_total"
ARCHIVE_TABLES = (ARCHIVE_TOTAL, "viewer_derived.speech_unit")
_REGISTRATION = """SELECT model FROM radio.transcript_model WHERE model=ANY(%(routes)s)
    AND source IN ('openvino','nvidia','speech') ORDER BY model"""
type SpeechState = Literal["done", "waiting", "no_speech", "failed", "not_allowed"]
STATES: tuple[SpeechState, ...] = ("done", "waiting", "no_speech", "failed", "not_allowed")


class SpeechUnit(NamedTuple):
    """One model's work unit, linked by its representative call's public reference."""

    model: str
    state: SpeechState
    key: str
    recording: str
    event: int  # only inside the read snapshot
    playable: bool


@dataclass(frozen=True)
class Projection:
    """Coverage counts and future drill-downs use the same (model, state) pairs."""

    state: Literal["current", "too_large", "unavailable"]
    models: tuple[str, ...] = ()
    units: tuple[SpeechUnit, ...] = ()
    generation: UUID | None = None
    as_of: str | None = None
    totals: tuple[tuple[str, SpeechState, int], ...] = ()

    def total(self, model: str, state: str) -> int:
        """Number of units in one bucket of the published generation."""
        return next((n for m, s, n in self.totals if (m, s) == (model, state)), 0)

    def counts(self) -> dict:
        totals = {model: dict.fromkeys(STATES, 0) for model in self.models}
        for unit in self.units:
            totals[unit.model][unit.state] += 1
        for model, state, count in self.totals:
            totals[model][state] = count
        return {
            "state": self.state,
            "models": [{"model": model, **counts} for model, counts in totals.items()],
            **({"generation": self.generation.hex, "as_of": self.as_of} if self.generation else {}),
        }


async def archive(conn: AsyncConnection) -> Projection | None:
    """Read the last complete recount, with its age even after a failed refresh."""
    if len(await refresh.existing(conn, *ARCHIVE_TABLES)) != len(ARCHIVE_TABLES):
        return None
    row = await (
        await conn.execute(
            "SELECT as_of,payload FROM viewer_derived.archive_total WHERE name='speech'"
        )
    ).fetchone()
    if row is None:
        return None
    at, payload = row
    models = tuple(payload["models"])
    return Projection(
        "current" if models else "unavailable",
        models,
        generation=UUID(payload["generation"]),
        as_of=stamp(at),
        totals=tuple(tuple(entry) for entry in payload["totals"]),
    )


# Same all-registered-versions test as transcript_queue's version-scoped rejection.
# Legacy attempts have only a failure and a version, and a single registered
# backend can still keep its version in the version column rather than settings.
_REJECTED = """coalesce(t.settings->'rejected_versions',
    CASE WHEN t.failure=%(text_rejected)s THEN jsonb_build_array(t.version) ELSE '[]'::jsonb END)
    ?& coalesce(nullif(array_remove(ARRAY[
        CASE WHEN m.source='openvino' THEN m.version ELSE m.settings->>'openvino' END,
        CASE WHEN m.source='nvidia' THEN m.version ELSE m.settings->>'nvidia' END],NULL),ARRAY[]::text[]),
        ARRAY[t.version])"""

# Both the live probe and the indexed duplicate-key lookup protect the same inputs.
_PROTECTED = f"""{content.ENCRYPTED} OR c.restricted OR (c.historical_reason IS NOT NULL AND (
    e.encrypted IS NOT FALSE OR NOT coalesce(e.fields->'encrypted'='false'::jsonb OR
        (p.name=ANY(%(analogue)s) AND coalesce(e.fields->'encrypted','null'::jsonb)='null'),false)
    ))"""

# Match the worker without reading transcript text or copying queue admission
# into a separate roll-up. Both read paths supply *whole* reception families.
_LINKED = f"""linked AS MATERIALIZED (
        SELECT e.id,e.uid,e.t,e.event_key AS key,r.uid AS recording,e.event_key||r.uid::text AS ref,c.mp3,
            coalesce(m.copy_of,e.id) AS original,p.name=ANY(%(air)s) AS air,p.name=ANY(%(audible)s) AS voice,
            coalesce((m.call IS NOT NULL OR c.historical_reason='accepted_without_observations')
                AND c.status='audio' AND right(c.mp3,4)='.mp3',false) AS playable,
            {_PROTECTED} AS protected
        FROM source c
        CROSS JOIN LATERAL (SELECT id,uid,t,event_key,recording_id,protocol_id,encrypted,fields
            FROM radio.event WHERE id=c.event_id AND kind='call' OFFSET 0) e
        CROSS JOIN LATERAL (SELECT uid FROM radio.recording WHERE id=e.recording_id OFFSET 0) r
        LEFT JOIN radio.protocol p ON p.id=e.protocol_id
        LEFT JOIN LATERAL (SELECT call,copy_of FROM radio.conversation_members
            WHERE call=e.id AND c.historical_reason IS NULL OFFSET 0) m ON true
        WHERE (SELECT complete FROM bounded))"""

_KEYS = """, keys AS (
    SELECT key,bool_or(protected) OR count(DISTINCT mp3)>1 AS blocked FROM linked GROUP BY key)"""
_LIVE = (
    """WITH source AS MATERIALIZED (
        SELECT event_id,mp3,status,restricted,historical_reason FROM radio.call LIMIT %(probe)s),
    bounded AS (SELECT count(*)<%(probe)s AS complete FROM source),
    """
    + _LINKED
    + _KEYS
)
_FULL = (
    f"""WITH routes AS MATERIALIZED (SELECT ARRAY({_REGISTRATION}) AS models),
    source AS (SELECT * FROM radio.call WHERE cardinality((SELECT models FROM routes))>0),
    bounded AS (SELECT true AS complete),
    """
    + _LINKED
    + _KEYS
)

# Recheck only these page representatives' current families. The copy_of and
# UID indexes find distant copies and same-key conflicts, including ones that
# appeared after the timer ran. Historical verdicts stand alone.
_PAGE = (
    f"""WITH routes AS MATERIALIZED (
        SELECT ARRAY(SELECT model FROM ({_REGISTRATION}) registered WHERE model=%(model)s) AS models),
    seed AS MATERIALIZED (
        SELECT DISTINCT coalesce(m.copy_of,c.event_id) AS event_id
        FROM unnest(%(events)s::bigint[]) AS i(id)
        CROSS JOIN LATERAL (SELECT event_id,historical_reason FROM radio.call WHERE event_id=i.id OFFSET 0) c
        LEFT JOIN LATERAL (SELECT copy_of FROM radio.conversation_members
            WHERE call=c.event_id AND c.historical_reason IS NULL OFFSET 0) m ON true),
    members AS (
        SELECT event_id FROM seed
        UNION ALL SELECT m.call FROM seed s CROSS JOIN LATERAL (
            SELECT call FROM radio.conversation_members WHERE copy_of=s.event_id OFFSET 0) m
        JOIN radio.call c ON c.event_id=m.call AND c.historical_reason IS NULL
        WHERE NOT EXISTS(SELECT FROM seed WHERE event_id=m.call)),
    source AS (SELECT c.* FROM members u CROSS JOIN LATERAL (
        SELECT * FROM radio.call WHERE event_id=u.event_id OFFSET 0) c),
    bounded AS (SELECT true AS complete),
    """
    + _LINKED
    + f""", local AS MATERIALIZED (
        SELECT * FROM linked WHERE original IN (SELECT event_id FROM seed)),
    keys AS MATERIALIZED (
        SELECT k.key,b.blocked FROM (SELECT DISTINCT key,uid FROM local) k CROSS JOIN LATERAL (
            SELECT bool_or({_PROTECTED}) OR count(DISTINCT c.mp3)>1 AS blocked
            FROM radio.event e JOIN radio.call c ON c.event_id=e.id
            LEFT JOIN radio.protocol p ON p.id=e.protocol_id
            WHERE e.kind='call' AND e.uid=k.uid AND e.event_key=k.key) b)"""
)


def _units(linked: str, models: str) -> str:
    return f""", groups AS MATERIALIZED (SELECT original,array_agg(ref ORDER BY ref) AS members,bool_or(blocked) AS blocked
        FROM {linked} JOIN keys USING(key) GROUP BY original),
    routed AS (
        SELECT c.id,c.uid,c.t,c.key,c.recording,c.mp3,m.model,
            CASE WHEN d.members IS NOT NULL AND d.preferred IS NULL THEN c.id ELSE g.original END AS unit,
            coalesce(d.preferred=c.ref,c.id=g.original) AS preferred,c.playable AND NOT g.blocked AS allowed
        FROM {linked} c JOIN groups g USING(original)
        CROSS JOIN LATERAL (SELECT model FROM unnest({models}) m(model)
            WHERE c.air=(model='atc-whisper')) m
        LEFT JOIN LATERAL (SELECT members,preferred FROM viewer.reception_choice
            WHERE members=g.members AND NOT g.blocked OFFSET 0) d ON true
        WHERE c.voice),
    held AS MATERIALIZED (
        SELECT a.*,t.state,t.digest,t.settings->>'copy_of' AS parent,t.settings->>'source_digest' AS source_digest,
            coalesce(t.state IN ('done','no speech'),false) AS success,
            CASE WHEN t.state='failed' AND t.failure<>%(text_rejected)s THEN t.attempts ELSE 0 END AS attempts,
            coalesce(t.state='failed' AND (t.failure=ANY(%(permanent)s) OR {_REJECTED}),false) AS rejected
        FROM routed a LEFT JOIN LATERAL (SELECT state,digest,settings,attempts,failure,version FROM radio.transcript
            WHERE event_key=a.key AND model=a.model AND a.allowed AND
            (settings->>'audio' IS NULL OR settings->>'audio'=encode(sha256(convert_to(a.mp3,'UTF8')),'hex'))
            OFFSET 0) t ON true LEFT JOIN radio.transcript_model m ON m.model=a.model),
    direct AS (SELECT DISTINCT unit,model,key,digest FROM held WHERE success AND parent IS NULL),
    readings AS MATERIALIZED (
        SELECT h.*,h.success AND (h.parent IS NULL OR d.key IS NOT NULL) AS complete
        FROM held h LEFT JOIN direct d
            ON (d.unit,d.model,d.key,d.digest)=(h.unit,h.model,h.parent,h.source_digest)),
    work AS (
        SELECT model,unit,
            (array_agg(id ORDER BY allowed DESC,(complete AND parent IS NULL) DESC,preferred DESC,id))[1] AS leader,
            CASE WHEN NOT bool_or(allowed) THEN 'not_allowed'
                WHEN bool_and(complete OR NOT allowed) THEN NULL -- use the direct reading's result
                WHEN NOT bool_or(complete) AND (max(attempts)>=%(attempts)s OR
                    (array_agg(rejected ORDER BY allowed DESC,preferred DESC,id))[1]) THEN 'failed'
                ELSE 'waiting' END AS state
        FROM readings GROUP BY model,unit),
    units AS (
        SELECT w.model,coalesce(w.state,replace(h.state,' ','_')) AS state,
            h.key,h.recording,h.id,h.allowed,h.uid,h.t
        FROM work w JOIN readings h ON h.id=w.leader AND h.model=w.model)"""


def _params() -> dict[str, Any]:
    return {
        "air": list(_AIR),
        "audible": sorted(AUDIBLE),
        "analogue": sorted(ANALOGUE),
        "routes": ["atc-whisper", *MODELS],
        "attempts": MAX_ATTEMPTS,
        "permanent": list(PERMANENT),
        "text_rejected": "rejected_text",
    }


async def registered(conn: AsyncConnection) -> list[str]:
    """Models advertised by shared workers, not by a separate local reader."""
    routes = await conn.execute(_REGISTRATION, _params())
    return [model async for (model,) in routes]


_ROUTES = "(SELECT models FROM routes)"
_ARCHIVE_UNITS = _FULL + _units("linked", _ROUTES)
_TOTALS = """, totals AS (
    SELECT coalesce(jsonb_agg(jsonb_build_array(model,state,n) ORDER BY model,state),'[]'::jsonb) AS counts
    FROM (SELECT model,state,count(*) AS n FROM units GROUP BY model,state) buckets)"""
RECOUNT = (
    _ARCHIVE_UNITS + _TOTALS + " SELECT models,counts FROM routes CROSS JOIN totals"
).encode()
_SAVE = (
    _ARCHIVE_UNITS
    + _TOTALS
    + """, saved AS (
        INSERT INTO viewer_derived.speech_unit(generation,model,state,key,recording,event,uid,t)
        SELECT %(generation)s,model,state,key,recording,id,uid,t FROM units)
    INSERT INTO viewer_derived.archive_total(name,as_of,payload)
    SELECT 'speech',statement_timestamp(),jsonb_build_object(
        'generation',%(generation)s::uuid,'models',models,'totals',counts)
    FROM routes CROSS JOIN totals
    ON CONFLICT(name) DO UPDATE SET as_of=excluded.as_of,payload=excluded.payload"""
).encode()


async def publish(conn: AsyncConnection) -> None:
    """Recount, insert worklist and update totals in one statement snapshot."""
    generation = uuid4()
    await conn.execute(_SAVE, _params() | {"generation": generation})
    # Only the editor-owned cache, not any radio data. Commit the retirement
    # with publication so current readers still see their whole generation.
    await conn.execute("DELETE FROM viewer_derived.speech_unit WHERE generation<>%s", (generation,))


_RECHECK = _PAGE + _units("local", _ROUTES)


def freeze_bucket(
    model: str, events: list[int], generation: UUID, state: str
) -> tuple[LiteralString, dict[str, Any]]:
    """Recheck a bounded archived bucket in the statement that writes the selection."""
    where = cast(
        LiteralString,
        f"""e.kind='call' AND e.id IN ({_RECHECK}
        SELECT u.id FROM units u JOIN viewer_derived.speech_unit old
            ON (old.event,old.model,old.state,old.key,old.recording)=(u.id,u.model,u.state,u.key,u.recording)
        WHERE old.generation=%(generation)s AND u.state=%(state)s AND u.id=ANY(%(events)s)
        AND EXISTS(SELECT FROM viewer_derived.archive_total
            WHERE name='speech' AND (payload->>'generation')::uuid=%(generation)s))""",
    )
    return where, _params() | {
        "events": events,
        "model": model,
        "generation": generation,
        "state": state,
    }


async def recheck(conn: AsyncConnection, model: str, events: list[int]) -> dict[int, SpeechUnit]:
    """Re-evaluate page candidates with all their current copies and privacy rules."""
    if not events:
        return {}
    rows = await conn.execute(
        (
            _RECHECK
            + " SELECT model,state,key,recording,id,allowed FROM units WHERE id=ANY(%(events)s)"
        ).encode(),
        _params() | {"events": events, "model": model},
    )
    return {
        event: SpeechUnit(name, state, key, recording.hex, event, allowed)
        async for name, state, key, recording, event, allowed in rows
    }


_QUALITY = """SELECT e.id,r.path,c.mp3,c.audio_seconds,e.seconds,e.fields,t.version,t.score,t.text,t.segments
    FROM unnest(%(events)s::bigint[],%(keys)s::text[],%(recordings)s::uuid[]) u(id,key,recording)
    CROSS JOIN LATERAL (SELECT * FROM radio.event WHERE id=u.id AND event_key=u.key AND kind='call'
        OFFSET 0) e
    JOIN radio.call c ON c.event_id=e.id JOIN radio.recording r ON r.id=e.recording_id AND r.uid=u.recording
    JOIN LATERAL (SELECT version,score,text,segments FROM radio.transcript
        WHERE event_key=u.key AND model=%(model)s AND state='done' AND score IS NOT NULL OFFSET 0) t ON true"""


async def quality(
    conn: AsyncConnection, model: str, units: list[SpeechUnit]
) -> dict[int, tuple[str, float]]:
    """Finite scores for finished, presentable readings in this projection's snapshot only."""
    done = [
        unit for unit in units if unit.model == model and unit.state == "done" and unit.playable
    ]
    if not done:
        return {}
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            _QUALITY,
            {
                "events": [unit.event for unit in done],
                "keys": [unit.key for unit in done],
                "recordings": [UUID(unit.recording) for unit in done],
                "model": model,
            },
        )
        return {
            row["id"]: (row["version"], row["score"])
            async for row in cur
            if math.isfinite(row["score"])
            and row["text"].strip()
            and not content.too_short(row)
            and content.words(row, f"{row['text']} {row['segments']}") != content.STORED
        }


async def project(conn: AsyncConnection, *, derived: bool = True) -> Projection:
    """Read the registered queue models and their work units in one viewer read snapshot.

    Use units only for a current projection. Filter by both model and state before paging
    links. Fresh ungrouped calls are not yet allowed; a copy set with any work left is
    waiting even if some copies already have text. Offline models do not advertise work.
    """
    if derived and (published := await archive(conn)) is not None:
        return published
    # Without stored reception choices, a loader-only copy cannot promise the same work units.
    if len(await refresh.existing(conn, *SOURCES)) != len(SOURCES):
        return Projection("unavailable")
    models = await registered(conn)
    if not models:
        return Projection("unavailable")
    rows = await conn.execute(
        (
            _LIVE
            + _units("linked", "%(models)s::text[]")
            + """
            SELECT b.complete,u.model,u.state,u.key,u.recording,u.id,u.allowed
            FROM bounded b LEFT JOIN units u ON true ORDER BY u.model,u.key,u.recording"""
        ).encode(),
        _params() | {"probe": _CALL_LIMIT + 1, "models": models},
    )
    units = []
    async for complete, model, state, key, recording, event, playable in rows:
        if not complete:
            return Projection("too_large")
        if model is not None:
            units.append(SpeechUnit(model, state, key, recording.hex, event, playable))
    return Projection("current", tuple(models), tuple(units))
