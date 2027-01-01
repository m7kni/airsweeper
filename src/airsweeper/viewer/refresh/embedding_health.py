"""Count document-hash coverage on the viewer worker's timer, not on writes."""

from psycopg import AsyncConnection

from airsweeper.viewer import jobs, refresh
from airsweeper.viewer.db import Database
from airsweeper.viewer.paging import stamp

_TOTALS = "viewer_derived.archive_total"
_COUNT_SECONDS = 15
LIVE_LIMIT = 10_000


async def published(conn: AsyncConnection) -> tuple[dict | None, bool]:
    """Return the last complete count, or whether the first count is still due."""
    if not await refresh.existing(conn, _TOTALS):
        return None, False
    row = await (
        await conn.execute(
            "SELECT as_of,payload FROM viewer_derived.archive_total WHERE name='embedding'"
        )
    ).fetchone()
    if row is None:
        return None, True
    counted, payload = row
    return {**payload, "as_of": stamp(counted)}, False


def archive(report: dict) -> bool:
    """Whether a live count would sample the last measured archive size."""
    vectors = sum(
        row["matched"] + row["orphaned"] + row["incompatible"] for row in report["models"]
    )
    return max(vectors, report["document_rows"]) > LIVE_LIMIT


# This one statement reads both sources and publishes in the same snapshot.
# Collapse hearings before joining to vectors, and models before joining back to
# documents. An aborted statement leaves the last whole count untouched.
_RECOUNT = """WITH documents AS MATERIALIZED (
    SELECT text_hash,count(*) AS items,count(*) FILTER(WHERE part='message') AS messages,
        count(*) FILTER(WHERE part='transcript') AS transcripts
    FROM radio.document GROUP BY text_hash
), vectors AS MATERIALIZED (
    SELECT v.text_hash,v.model,coalesce(vector_dims(v.vec)=m.dimensions,false) AS compatible
    FROM radio.embedding v LEFT JOIN radio.embedding_model m ON m.id=v.model
), vector_counts AS (
    SELECT v.model,count(*) FILTER(WHERE d.text_hash IS NOT NULL AND v.compatible) AS matched,
        count(*) FILTER(WHERE d.text_hash IS NULL) AS orphaned,
        count(*) FILTER(WHERE d.text_hash IS NOT NULL AND NOT v.compatible) AS incompatible
    FROM vectors v LEFT JOIN documents d USING(text_hash) GROUP BY v.model
), model_totals AS (
    SELECT m.name,m.dimensions,m.id IS NOT NULL AS registered,
        coalesce(sum(v.matched),0)::bigint AS matched,coalesce(sum(v.orphaned),0)::bigint AS orphaned,
        coalesce(sum(v.incompatible),0)::bigint AS incompatible
    FROM radio.embedding_model m FULL JOIN vector_counts v ON v.model=m.id
    GROUP BY m.id,m.name,m.dimensions
), vector_hashes AS (
    SELECT text_hash FROM vectors WHERE compatible GROUP BY text_hash
), document_counts AS (
    SELECT p.part,sum(p.items)::bigint AS possible,
        coalesce(sum(p.items) FILTER(WHERE v.text_hash IS NOT NULL),0)::bigint AS matched,
        count(*) AS hashes,count(v.text_hash) AS matched_hashes
    FROM documents d LEFT JOIN vector_hashes v USING(text_hash)
    CROSS JOIN LATERAL (VALUES ('message',d.messages),('transcript',d.transcripts)) p(part,items)
    WHERE p.items>0 GROUP BY p.part
), document_totals AS (
    SELECT k.part,jsonb_build_array(coalesce(d.possible,0),coalesce(d.matched,0),
        coalesce(d.hashes,0),coalesce(d.matched_hashes,0)) AS counts
    FROM (VALUES ('message'),('transcript')) k(part) LEFT JOIN document_counts d USING(part)
)
INSERT INTO viewer_derived.archive_total(name,as_of,payload)
SELECT 'embedding',statement_timestamp(),jsonb_build_object(
    'models',coalesce((SELECT jsonb_agg(m ORDER BY name,dimensions) FROM model_totals m),'[]'::jsonb),
    'document_rows',(SELECT coalesce(sum(items),0) FROM documents),
    'documents',(SELECT jsonb_object_agg(part,counts) FROM document_totals))
ON CONFLICT(name) DO UPDATE SET as_of=excluded.as_of,payload=excluded.payload"""


@jobs.every(300)
async def recount(db: Database) -> None:
    """Publish a new count if no other viewer worker is counting embeddings."""
    async with db.edit(_COUNT_SECONDS) as conn:
        if (
            len(
                await refresh.existing(
                    conn, _TOTALS, "radio.document", "radio.embedding", "radio.embedding_model"
                )
            )
            != 4
        ):
            return
        lock = await conn.execute(
            "SELECT pg_try_advisory_xact_lock(319000403,hashtext('embedding archive totals'))"
        )
        if await lock.fetchone() == (True,):
            await conn.execute(_RECOUNT)
