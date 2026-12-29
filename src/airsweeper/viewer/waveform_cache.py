"""Derived storage for local waveform vectors, separate from text search.

No job or route is registered here. Pass a model space only for an opted-in
local model. The media reader must still confirm a complete, permitted clip
before supplying a vector or using a candidate. Catalogue rows alone cannot
establish that. Stop writers before purging the cache.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import class_row

from airsweeper.viewer.db import Database
from airsweeper.viewer.media.catalogue import _ORDER


@dataclass(frozen=True, slots=True)
class Target:
    """Keep the selected model and manifest with the item across a batch."""

    recording: UUID
    key: str
    set_id: int
    seal: str
    space: str


@dataclass(frozen=True, slots=True)
class Candidate:
    """Internal neighbour. Both clip digests are for validation, not publication."""

    recording: UUID
    key: str
    freq_hz: int
    t: datetime
    clip_hash: str
    source_hash: str


# Match the catalogue even when a newer set supersedes a still available set.
# waveform-v1 consumes 8192 samples at 48 kS/s. Never substitute another set.
_ITEMS = f"""FROM viewer_derived.unknown_signal u
    JOIN LATERAL (SELECT id,seal,state FROM viewer_derived.clip_set s
        WHERE s.recording=u.recording AND s.attempt IS NOT NULL
        ORDER BY {_ORDER} LIMIT 1) s ON s.state='available' AND s.seal IS NOT NULL
        AND u.checked_reason IS NULL AND u.freq_hz IS NOT NULL
        AND u.seconds >= 8192.0/48000 AND u.bandwidth_hz BETWEEN 1 AND 48000"""
_CLIP = """SELECT FROM viewer_derived.clip c WHERE c.set_id=s.id
    AND c.state='available' AND c.sha256="""
_CURRENT = f"""{_ITEMS}
    JOIN viewer_derived.signal_embedding e USING(recording,key)
    WHERE e.set_id=s.id AND e.seal=s.seal AND e.space=%s AND e.vec IS NOT NULL
        AND EXISTS ({_CLIP}e.clip_hash)"""


async def pending(db: Database, space: str | None) -> list[Target]:
    """Fetch one batch. Retry deferred items after a day or on model or seal change."""
    if not space:
        return []
    async with db.read() as conn, conn.cursor(row_factory=class_row(Target)) as cur:
        await cur.execute(
            f"""SELECT u.recording,u.key,s.id AS set_id,s.seal,%s::text AS space {_ITEMS}
            LEFT JOIN viewer_derived.signal_embedding e USING(recording,key)
            WHERE e.space IS DISTINCT FROM %s OR e.set_id<>s.id OR e.seal IS DISTINCT FROM s.seal
                OR (e.vec IS NULL AND e.tried<now()-interval '1 day')
                OR (e.vec IS NOT NULL AND NOT EXISTS ({_CLIP}e.clip_hash))
            ORDER BY u.t DESC,u.key DESC,u.recording DESC LIMIT 16""",
            (space, space),
        )
        return await cur.fetchall()


async def store(
    conn: AsyncConnection, target: Target, clip_hash: str | None, vector: list[float] | None
) -> bool:
    """Store one result or defer with two nulls. Ignore superseded work."""
    if not target.space:
        return False
    result = await conn.execute(
        f"""INSERT INTO viewer_derived.signal_embedding
            (recording,key,set_id,seal,space,clip_hash,vec)
        SELECT u.recording,u.key,s.id,s.seal,%s,%s,%s::vector {_ITEMS}
        WHERE u.recording=%s AND u.key=%s AND s.id=%s AND s.seal=%s
            AND (%s::text IS NULL OR EXISTS ({_CLIP}%s))
        ON CONFLICT(recording,key) DO UPDATE SET set_id=excluded.set_id,seal=excluded.seal,
            space=excluded.space,clip_hash=excluded.clip_hash,vec=excluded.vec,tried=now()""",
        (
            target.space,
            clip_hash,
            str(vector) if vector is not None else None,
            target.recording,
            target.key,
            target.set_id,
            target.seal,
            clip_hash,
            clip_hash,
        ),
    )
    return result.rowcount == 1


async def indexed(
    conn: AsyncConnection, items: list[tuple[UUID, str]], space: str
) -> list[dict[str, str]]:
    """Intersect a bounded result page with the current sealed index."""
    if not items:
        return []
    rows = await conn.execute(
        f"""SELECT e.recording,e.key {_CURRENT}
        AND (e.recording,e.key) IN (SELECT * FROM unnest(%s::uuid[],%s::text[]))""",
        (space, [rec for rec, _ in items], [key for _, key in items]),
    )
    return [{"recording": rec.hex, "key": key} async for rec, key in rows]


async def neighbours(
    conn: AsyncConnection, recording: UUID, key: str, space: str | None
) -> list[Candidate]:
    """Shortlist up to ten neighbours in the same model space, not public results."""
    if not space:
        return []
    async with conn.cursor(row_factory=class_row(Candidate)) as cur:
        await cur.execute(
            f"""WITH source AS (SELECT e.vec,e.clip_hash {_CURRENT}
                AND e.recording=%s AND e.key=%s)
            SELECT e.recording,e.key,u.freq_hz,u.t,e.clip_hash,
                (SELECT clip_hash FROM source) AS source_hash {_CURRENT}
                AND (e.recording,e.key)<>(%s,%s) AND EXISTS (TABLE source)
            ORDER BY e.vec <=> (SELECT vec FROM source) LIMIT 10""",
            (space, recording, key, space, recording, key),
        )
        return await cur.fetchall()


async def purge(conn: AsyncConnection) -> None:
    """Forget vectors and deferred attempts without changing any catalogue rows."""
    await conn.execute("DELETE FROM viewer_derived.signal_embedding")
