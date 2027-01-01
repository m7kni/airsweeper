"""Read shared speech work, independently of the search and embedding indexes."""

import math
from dataclasses import dataclass
from typing import Literal, NamedTuple
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from airsweeper.listen.speech_backend import MAX_ATTEMPTS, PERMANENT, TEXT_REJECTED
from airsweeper.listen.transcript_queue import VERSION_REJECTED
from airsweeper.listen_cohere import MODELS
from airsweeper.viewer import content, refresh
from airsweeper.viewer.files import ANALOGUE, AUDIBLE

# A copy or a conflicting event key can be on another recording. Never report
# totals from a truncated set, even if its rows happen to fit the selected model.
_CALL_LIMIT = 1000
_AIR = ("airband-am", "military-am")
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

    def counts(self) -> dict:
        totals = {model: dict.fromkeys(STATES, 0) for model in self.models}
        for unit in self.units:
            totals[unit.model][unit.state] += 1
        return {
            "state": self.state,
            "models": [{"model": model, **counts} for model, counts in totals.items()],
        }


# Match listen.transcript_queue eligibility and retry/copy semantics, without
# running the worker's unbounded queue query or looking at transcript text.
_SQL = f"""WITH source AS MATERIALIZED (
        SELECT event_id,mp3,status,restricted,historical_reason FROM radio.call LIMIT %(probe)s),
    bounded AS (SELECT count(*)<%(probe)s AS complete FROM source),
    linked AS MATERIALIZED (
        SELECT e.id,e.event_key AS key,r.uid AS recording,e.event_key||r.uid::text AS ref,c.mp3,
            coalesce(m.copy_of,e.id) AS original,p.name=ANY(%(air)s) AS air,p.name=ANY(%(audible)s) AS voice,
            coalesce((m.call IS NOT NULL OR c.historical_reason='accepted_without_observations')
                AND c.status='audio' AND right(c.mp3,4)='.mp3',false) AS playable,
            {content.ENCRYPTED} OR c.restricted OR (c.historical_reason IS NOT NULL AND (
                e.encrypted IS NOT FALSE OR NOT coalesce(e.fields->'encrypted'='false'::jsonb OR
                    (p.name=ANY(%(analogue)s) AND coalesce(e.fields->'encrypted','null'::jsonb)='null'),false)
            )) AS protected
        FROM source c
        CROSS JOIN LATERAL (SELECT id,event_key,recording_id,protocol_id,encrypted,fields
            FROM radio.event WHERE id=c.event_id AND kind='call' OFFSET 0) e
        CROSS JOIN LATERAL (SELECT uid FROM radio.recording WHERE id=e.recording_id OFFSET 0) r
        LEFT JOIN radio.protocol p ON p.id=e.protocol_id
        LEFT JOIN LATERAL (SELECT call,copy_of FROM radio.conversation_members
            WHERE call=e.id AND c.historical_reason IS NULL OFFSET 0) m ON true
        WHERE (SELECT complete FROM bounded)),
    keys AS (SELECT key,bool_or(protected) OR count(DISTINCT mp3)>1 AS blocked FROM linked GROUP BY key),
    groups AS MATERIALIZED (SELECT original,array_agg(ref ORDER BY ref) AS members,bool_or(blocked) AS blocked
        FROM linked JOIN keys USING(key) GROUP BY original),
    routed AS (
        SELECT c.id,c.key,c.recording,c.mp3,m.model,
            CASE WHEN d.members IS NOT NULL AND d.preferred IS NULL THEN c.id ELSE g.original END AS unit,
            coalesce(d.preferred=c.ref,c.id=g.original) AS preferred,c.playable AND NOT g.blocked AS allowed
        FROM linked c JOIN groups g USING(original)
        CROSS JOIN LATERAL (SELECT model FROM unnest(%(models)s::text[]) m(model)
            WHERE c.air=(model='atc-whisper')) m
        LEFT JOIN LATERAL (SELECT members,preferred FROM viewer.reception_choice
            WHERE members=g.members AND NOT g.blocked OFFSET 0) d ON true
        WHERE c.voice),
    held AS MATERIALIZED (
        SELECT a.*,t.state,t.digest,t.settings->>'copy_of' AS parent,t.settings->>'source_digest' AS source_digest,
            coalesce(t.state IN ('done','no speech'),false) AS success,
            CASE WHEN t.state='failed' AND t.failure<>%(text_rejected)s THEN t.attempts ELSE 0 END AS attempts,
            coalesce(t.state='failed' AND (t.failure=ANY(%(permanent)s) OR {VERSION_REJECTED}),false) AS rejected
        FROM routed a LEFT JOIN LATERAL (SELECT state,digest,settings,attempts,failure,version FROM radio.transcript
            WHERE event_key=a.key AND model=a.model AND a.allowed AND
            (settings->>'audio' IS NULL OR settings->>'audio'=encode(sha256(convert_to(a.mp3,'UTF8')),'hex'))
            OFFSET 0) t ON true
        LEFT JOIN radio.transcript_model m ON m.model=a.model),
    readings AS MATERIALIZED (
        SELECT h.*,h.success AND (h.parent IS NULL OR coalesce((h.unit,h.model,h.parent,h.source_digest)
            IN (SELECT unit,model,key,digest FROM held WHERE success AND parent IS NULL),false)) AS complete
        FROM held h),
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
        SELECT w.model,coalesce(w.state,replace(h.state,' ','_')) AS state,h.key,h.recording,h.id,h.allowed
        FROM work w JOIN readings h ON h.id=w.leader AND h.model=w.model)
    SELECT b.complete,u.model,u.state,u.key,replace(u.recording::text,'-',''),u.id,u.allowed
    FROM bounded b LEFT JOIN units u ON true ORDER BY u.model,u.key,u.recording"""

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


async def project(conn: AsyncConnection) -> Projection:
    """Read the registered queue models and their work units in one viewer read snapshot.

    Use units only for a current projection. Filter by both model and state before paging
    links. Fresh ungrouped calls are not yet allowed; a copy set with any work left is
    waiting even if some copies already have text. Offline models do not advertise work.
    """
    # Without stored reception choices, a loader-only copy cannot promise the same work units.
    tables = (
        "radio.transcript_model",
        "radio.transcript",
        "radio.conversation_members",
        "viewer.reception_choice",
    )
    if len(await refresh.existing(conn, *tables)) != len(tables):
        return Projection("unavailable")
    routes = await conn.execute(
        """SELECT model FROM radio.transcript_model WHERE model=ANY(%s)
            AND source IN ('openvino','nvidia','speech') ORDER BY model""",
        (["atc-whisper", *MODELS],),
    )
    models = [model async for (model,) in routes]
    if not models:
        return Projection("unavailable")
    rows = await conn.execute(
        _SQL.encode(),
        {
            "probe": _CALL_LIMIT + 1,
            "air": list(_AIR),
            "audible": sorted(AUDIBLE),
            "analogue": sorted(ANALOGUE),
            "models": models,
            "attempts": MAX_ATTEMPTS,
            "permanent": list(PERMANENT),
            "text_rejected": TEXT_REJECTED,
            "versions": None,
        },
    )
    units = []
    async for complete, model, state, key, recording, event, playable in rows:
        if not complete:
            return Projection("too_large")
        if model is not None:
            units.append(SpeechUnit(model, state, key, recording, event, playable))
    return Projection("current", tuple(models), tuple(units))
