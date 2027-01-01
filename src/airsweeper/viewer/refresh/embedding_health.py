"""Count sender passage coverage on the viewer worker's timer, not on writes."""

from contextlib import aclosing
from uuid import UUID

from psycopg import AsyncConnection

from airsweeper.viewer import embedding, jobs, refresh
from airsweeper.viewer.db import Database
from airsweeper.viewer.paging import stamp
from airsweeper.viewer.refresh import coverage

_TOTALS = "viewer_derived.archive_total"
_PASSAGES = "viewer_derived.coverage_passage"
_COUNT_SECONDS = 15
LIVE_LIMIT = 10_000


async def published(conn: AsyncConnection) -> tuple[dict | None, bool]:
    """Return the last complete passage count, or whether the first count is due."""
    if not await refresh.existing(conn, _TOTALS):
        return None, False
    row = await (
        await conn.execute(
            "SELECT as_of,payload FROM viewer_derived.archive_total WHERE name='embedding'"
        )
    ).fetchone()
    if row is None or "passages" not in row[1]:
        return None, True
    counted, payload = row
    return {**payload, "as_of": stamp(counted)}, False


def archive(report: dict) -> bool:
    """Whether a live count would sample the last measured archive size."""
    vectors = sum(
        row["matched"] + row["orphaned"] + row["incompatible"] for row in report["models"]
    )
    return max(vectors, report["passage_rows"]) > LIVE_LIMIT


# The same per-kind counts for the timed result and the bounded read path. Count
# occurrences as well as distinct passage keys, and don't multiply by models.
_KIND_TOTALS = """kind_counts AS (
    SELECT p.kind,sum(p.items)::bigint AS possible,
        coalesce(sum(p.items) FILTER(WHERE v.text_hash IS NOT NULL),0)::bigint AS matched,
        count(*) AS hashes,count(v.text_hash) AS matched_hashes
    FROM passages p LEFT JOIN vector_hashes v USING(text_hash)
    GROUP BY p.kind
), kind_totals AS (
    SELECT k.kind,jsonb_build_array(coalesce(d.possible,0),coalesce(d.matched,0),
        coalesce(d.hashes,0),coalesce(d.matched_hashes,0)) AS counts
    FROM (VALUES ('message'),('transcript')) k(kind) LEFT JOIN kind_counts d USING(kind)
)"""

# The recording scheduler applies source revisions before invalidating the rows
# that read them. Don't publish in that gap, or while any projection is partial.
_READY = """ready AS MATERIALIZED (
    SELECT true WHERE NOT EXISTS(SELECT FROM loads l LEFT JOIN valid v USING(recording)
        WHERE v.recording IS NULL)
    AND NOT EXISTS(SELECT FROM radio.dirty_recording d
        LEFT JOIN viewer_derived.recording_seen s USING(recording)
        WHERE d.revision IS DISTINCT FROM s.revision)
)"""

_RECOUNT = f"""{_READY}, passages AS MATERIALIZED (
    SELECT lower(field) AS kind,left(encode(digest,'hex'),32)::uuid AS text_hash,sum(items) AS items
    FROM viewer_derived.coverage_passage JOIN valid USING(recording)
    WHERE EXISTS(TABLE ready) GROUP BY 1,2
), passage_hashes AS (
    SELECT DISTINCT text_hash FROM passages
), vectors AS MATERIALIZED (
    SELECT v.text_hash,v.model,coalesce(vector_dims(v.vec)=m.dimensions,false) AS compatible
    FROM radio.embedding v LEFT JOIN radio.embedding_model m ON m.id=v.model
    WHERE EXISTS(TABLE ready)
), vector_counts AS (
    SELECT v.model,count(*) FILTER(WHERE p.text_hash IS NOT NULL AND v.compatible) AS matched,
        count(*) FILTER(WHERE p.text_hash IS NULL) AS orphaned,
        count(*) FILTER(WHERE p.text_hash IS NOT NULL AND NOT v.compatible) AS incompatible
    FROM vectors v LEFT JOIN passage_hashes p USING(text_hash) GROUP BY v.model
), model_totals AS (
    SELECT m.name,m.dimensions,m.id IS NOT NULL AS registered,
        coalesce(sum(v.matched),0)::bigint AS matched,coalesce(sum(v.orphaned),0)::bigint AS orphaned,
        coalesce(sum(v.incompatible),0)::bigint AS incompatible
    FROM radio.embedding_model m FULL JOIN vector_counts v ON v.model=m.id
    GROUP BY m.id,m.name,m.dimensions
), vector_hashes AS (
    SELECT DISTINCT text_hash FROM vectors WHERE compatible
), {_KIND_TOTALS}
INSERT INTO viewer_derived.archive_total(name,as_of,payload)
SELECT 'embedding',statement_timestamp(),jsonb_build_object(
    'models',coalesce((SELECT jsonb_agg(m ORDER BY name,dimensions) FROM model_totals m),'[]'::jsonb),
    'passage_rows',(SELECT coalesce(sum(items),0) FROM passages),
    'passages',(SELECT jsonb_object_agg(kind,counts) FROM kind_totals))
FROM ready WHERE true ON CONFLICT(name) DO UPDATE SET as_of=excluded.as_of,payload=excluded.payload"""


async def _sample_passages(conn: AsyncConnection, status: dict, limit: int):
    if status["summary"]:
        if status["loading"] or not await refresh.existing(conn, _PASSAGES):
            return None
        rows = await (
            await conn.execute(
                f"""{await coverage.current(conn)}, {_READY}
                SELECT lower(field),digest,items FROM ready LEFT JOIN LATERAL (
                    SELECT field,digest,items FROM viewer_derived.coverage_passage
                    JOIN valid USING(recording) LIMIT %s
                ) p ON true""".encode(),
                (limit,),
            )
        ).fetchall()
        return [row for row in rows if row[1] is not None] if rows else None
    # Small copies use the sender's live extractor even before the first worker
    # pass. Don't check the configured model or sending consent for a shared index.
    options = {"speech": True, "allowed": list(embedding.TYPES)}
    rows = []
    async with aclosing(embedding.passages(conn, options, vector_state=False)) as live:
        async for row in live:
            rows.append((row["field"].lower(), row["digest"], 1))
            if len(rows) == limit:
                break
    return rows


_SAMPLE = f"""WITH source AS MATERIALIZED (
    SELECT text_hash,kind,items FROM unnest(%(keys)s::uuid[],%(kinds)s::text[],%(items)s::bigint[])
        s(text_hash,kind,items)
), passages AS MATERIALIZED (
    SELECT text_hash,kind,sum(items) AS items FROM source GROUP BY text_hash,kind
), passage_hashes AS MATERIALIZED (
    SELECT DISTINCT text_hash FROM passages
), sample AS MATERIALIZED (
    SELECT text_hash,model,vec FROM radio.embedding ORDER BY text_hash,model LIMIT %(probe)s
), vectors AS (
    SELECT b.text_hash,p.text_hash IS NOT NULL AS found,
        coalesce(vector_dims(b.vec)=m.dimensions,false) AS compatible
    FROM (SELECT * FROM sample LIMIT %(take)s) b
    LEFT JOIN passage_hashes p USING(text_hash) LEFT JOIN radio.embedding_model m ON m.id=b.model
), vector_hashes AS (
    -- Coverage of the sampled passages can test all models by the embedding key.
    SELECT p.text_hash FROM passage_hashes p CROSS JOIN LATERAL (
        SELECT 1 FROM radio.embedding b JOIN radio.embedding_model m ON m.id=b.model
        WHERE b.text_hash=p.text_hash AND vector_dims(b.vec)=m.dimensions LIMIT 1
    ) hit
), {_KIND_TOTALS}
SELECT count(*),count(*) FILTER(WHERE found AND compatible),count(*) FILTER(WHERE found AND NOT compatible),
    (SELECT count(*) FROM sample)>%(take)s,(SELECT jsonb_object_agg(kind,counts) FROM kind_totals)
FROM vectors"""


async def sampled(conn: AsyncConnection, status: dict, take: int) -> dict:
    """Read bounded health counts until a timed archive count is available."""
    rows = await _sample_passages(conn, status, take + 1)
    if rows is None:
        return {}
    chosen = rows[:take]
    counts = await (
        await conn.execute(
            _SAMPLE,
            {
                "probe": take + 1,
                "take": take,
                "keys": [UUID(bytes=digest[:16]) for _, digest, _ in chosen],
                "kinds": [kind for kind, _, _ in chosen],
                "items": [items for _, _, items in chosen],
            },
        )
    ).fetchone()
    assert counts is not None
    vectors, matched, incompatible, vectors_sampled, kinds = counts
    passages_sampled = len(rows) > take
    return {
        "matched": matched,
        "incompatible": incompatible,
        # Without all eligible passage keys we cannot call an unchecked vector an orphan.
        **({"orphaned": vectors - matched - incompatible} if not passages_sampled else {}),
        "vectors_sampled": vectors_sampled,
        "passages_sampled": passages_sampled,
        "passages": kinds,
    }


@jobs.every(300)
async def recount(db: Database) -> None:
    """Publish a complete snapshot if no other viewer worker is counting it."""
    async with db.edit(_COUNT_SECONDS) as conn:
        if (
            len(
                await refresh.existing(
                    conn, _TOTALS, _PASSAGES, "radio.embedding", "radio.embedding_model"
                )
            )
            != 4
        ):
            return
        lock = await conn.execute(
            "SELECT pg_try_advisory_xact_lock(319000403,hashtext('embedding archive totals'))"
        )
        if await lock.fetchone() == (True,):
            await conn.execute(f"{await coverage.current(conn)}, {_RECOUNT}".encode())
