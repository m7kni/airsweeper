"""Queue totals and viewer job controls. Keep inputs, results and worker details private."""

from __future__ import annotations

from typing import Any, LiteralString
from uuid import UUID

from psycopg import AsyncConnection

from .errors import Problem
from .refresh import existing


async def queue_counts(conn: AsyncConnection) -> dict[str, dict[str, int] | None]:
    """Read one Database.read() snapshot. None means absent, {} means empty.

    Count jobs across all plans, control rows (not effective worker modes), and
    call/model pairs. Embeddings count sends, not eligible texts: a reservation
    without a vector may still be in flight and is not safe to retry.
    """
    tables = await existing(
        conn,
        "viewer.job",
        "radio.harvest_job",
        "radio.harvest_control",
        "radio.call_transcript",
        "radio.embedding_send",
        "radio.embedding",
    )

    async def counts(query: LiteralString, *states: str) -> dict[str, int]:
        totals: dict[str, int] = {}
        async for state, count in await conn.execute(query):
            key = state if state in states else "other"
            totals[key] = totals.get(key, 0) + count
        return totals

    queues: dict[str, dict[str, int] | None] = {
        "viewer": None,
        "harvest": None,
        "harvest_control": None,
        "transcription": None,
        "embeddings": None,
    }
    if "viewer.job" in tables:
        queues["viewer"] = await counts(
            """SELECT CASE WHEN state='waiting' AND spec ? '_paused' THEN 'paused' ELSE state END,
                count(*) FROM viewer.job GROUP BY 1""",
            "paused",
            "waiting",
            "running",
            "done",
            "failed",
            "cancelled",
        )
    if "radio.harvest_job" in tables:
        queues["harvest"] = await counts(
            "SELECT state,count(*) FROM radio.harvest_job GROUP BY state",
            "kept",
            "ready",
            "running",
            "done",
            "error",
        )
    if "radio.harvest_control" in tables:
        queues["harvest_control"] = await counts(
            "SELECT mode,count(*) FROM radio.harvest_control GROUP BY mode",
            "resume",
            "pause",
            "drain",
            "stop",
        )
    if "radio.call_transcript" in tables:
        queues["transcription"] = await counts(
            "SELECT state,count(*) FROM radio.call_transcript GROUP BY state",
            "waiting",
            "not allowed",
            "done",
            "no speech",
            "failed",
        )
    if {"radio.embedding_send", "radio.embedding"} <= tables:
        queues["embeddings"] = await counts(
            """SELECT CASE WHEN e.text_hash IS NULL THEN 'reserved' ELSE 'done' END,count(*)
            FROM radio.embedding_send s LEFT JOIN radio.embedding e USING(model,text_hash)
            GROUP BY 1""",
            "reserved",
            "done",
        )
    return queues


async def actionable(conn: AsyncConnection, *, clips: bool) -> list[dict[str, Any]]:
    """Never expose job inputs, errors or answers. Only a clip can safely start over."""
    rows = await conn.execute(
        """SELECT id,kind,state,spec ? '_paused',
            CASE WHEN state='failed' OR spec ? '_paused' THEN xmin::text
                 ELSE coalesce(spec->>'_control','0') END
        FROM viewer.job
        WHERE NOT cancel AND (state IN ('waiting','running')
            OR (state='failed' AND kind='clip_decode' AND %s))
        ORDER BY (spec ? '_paused') DESC,seq LIMIT 100""",
        (clips,),
    )
    return [
        {
            "id": str(key),
            "kind": kind if kind in ("edit", "turn", "export", "clip_decode") else "other",
            "action": "retry" if state == "failed" else "resume" if paused else "pause",
            "version": version,
        }
        async for key, kind, state, paused, version in rows
    ]


async def change_job(conn: AsyncConnection, number: UUID, action: str, version: str) -> None:
    """The step lock fences the old worker. Preserve the bookmark and failure budget on hold."""
    # Progress changes xmin on every step. While runnable, use the last
    # operator transition instead. Only paused and failed rows are stationary.
    query: LiteralString
    if action == "pause":
        query = """UPDATE viewer.job SET spec=spec || '{"_paused":true}'::jsonb,
            state='waiting',worker=NULL,lease=NULL,tries=CASE WHEN state='running' THEN greatest(tries-1,0) ELSE tries END
            WHERE id=%s AND coalesce(spec->>'_control','0')=%s AND state IN ('waiting','running')
            AND NOT cancel AND NOT (spec ? '_paused')"""
    elif action == "resume":
        query = """UPDATE viewer.job SET spec=(spec-'_paused') || jsonb_build_object('_control',xmin::text)
            WHERE id=%s AND xmin::text=%s
            AND state='waiting' AND NOT cancel AND spec ? '_paused'"""
    elif action == "retry":
        query = """UPDATE viewer.job SET state='waiting',worker=NULL,lease=NULL,tries=0,
            spec=spec || jsonb_build_object('_control',xmin::text),
            error=NULL,finished=NULL,started=NULL,progress=0,place=0,result=NULL
            WHERE id=%s AND xmin::text=%s AND state='failed' AND NOT cancel AND kind='clip_decode'
            AND EXISTS(SELECT FROM viewer.clip_run WHERE job=viewer.job.id)"""
    else:
        raise Problem("bad_action", "Choose pause, resume or retry.")
    changed = await conn.execute(query, (number, version))
    if not changed.rowcount:
        raise Problem("stale_job", "This job changed. Refresh and try again.", 409)
    if action == "retry":
        await conn.execute(
            "UPDATE viewer.clip_run SET answer=NULL,version=NULL WHERE job=%s", (number,)
        )
