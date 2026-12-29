"""Count search coverage alongside the word index, not on opening a page."""

from typing import LiteralString
from uuid import UUID

from psycopg import AsyncConnection

from airsweeper.viewer import content, jobs, meaning, refresh
from airsweeper.viewer.db import Database

STEP = "text-coverage"  # after search in the refresh order
# Bump the projection name when passage eligibility changes. The worker then
# revisits unchanged recordings without rebuilding the word or field indexes.
PASSAGES = "meaning-passages-v2"
MODELS = "coverage-models"
# Join the load stamps as a set. Looking up a stamp in the materialised list
# separately for each edit multiplies the edit count by the recording count.
# Keep the item lookups on their keys even with thousands of active edits.
_INDEX = """LEFT JOIN LATERAL (SELECT status FROM call WHERE event_id=e.id OFFSET 0) c ON true
    LEFT JOIN viewer_derived.loaded l ON l.recording=b.recording AND l.step='search'
    LEFT JOIN LATERAL (SELECT id,text,transcript,title,place,identities FROM viewer_derived.search_item
        WHERE recording=b.recording AND uid=e.uid AND event=e.id AND t=e.t OFFSET 0) s
        ON l.stamp=b.stamp AND l.failed IS NULL"""
JOIN = f"""FROM event e JOIN recording r ON e.recording_id=r.id
    JOIN loads b ON b.recording=r.uid {_INDEX}"""
TEXT = f"""coalesce(NOT {content.ENCRYPTED} AND
    CASE WHEN e.kind='call' THEN s.transcript<>'' ELSE s.text<>'' END,false)"""
# Shared with the live path. Edited frames and unknown signals are added separately at read time.
WORTH = "(e.kind IN ('message','call') OR e.kind='signal' AND p.name<>'unknown')"


def words(*, edited: bool = False) -> str:
    """Count the same fields on a recording or just the items added by edits."""
    source = f"FROM edited e JOIN loads b ON b.recording=e.recording {_INDEX}" if edited else JOIN
    return f"""SELECT e.t::date AS day,v.field,'Words' AS model,v.ready,
    l.failed IS NOT NULL AND s.id IS NULL AS failed,
    l.failed IS NULL AND s.id IS NULL AS waiting,l.at AS updated
    {source} LEFT JOIN protocol p ON p.id=e.protocol_id
    CROSS JOIN LATERAL (VALUES
        ('Message',e.kind='message' AND NOT {content.ENCRYPTED},s.text<>''),
        ('Transcript',e.kind='call' AND NOT {content.ENCRYPTED},s.transcript<>''),
        ('Type',e.protocol_id IS NOT NULL,s.title<>''),
        ('Place',NOT {content.ENCRYPTED},s.place<>''),('Identity',true,cardinality(s.identities)>0)
    ) v(field,possible,ready) WHERE v.possible"""


COUNTS = """SELECT day,field,model,count(*) possible,count(*) FILTER(WHERE ready) ready,
    count(*) FILTER(WHERE failed) failed,count(*) FILTER(WHERE waiting) waiting,
    max(updated) updated FROM fields GROUP BY day,field,model"""


async def fields(conn: AsyncConnection, where: LiteralString) -> str:
    """Word and model states. A completed reading may still be waiting for the word index."""
    models = ""
    if await refresh.existing(conn, "radio.call_transcript"):
        models = f"""UNION ALL SELECT e.t::date,'Speech',t.model,
            t.state='done' AND strpos(s.transcript,t.text)>0,
            t.state='failed', t.state='waiting' OR (t.state='done' AND coalesce(strpos(s.transcript,t.text),0)=0),t.loaded
            {JOIN} CROSS JOIN LATERAL (SELECT model,state,text,loaded FROM radio.call_transcript
                WHERE event_id=e.id OFFSET 0) t
            WHERE e.kind='call' AND t.state<>'not allowed' AND NOT {content.ENCRYPTED} {where}"""
    return f"{words()} AND {WORTH} {where} {models}"


async def current(conn: AsyncConnection) -> str:
    """Only publish a summary of the same load as the word index, never its predecessor."""
    return f"""WITH loads AS MATERIALIZED ({await refresh._stamps(conn)}),
        valid AS MATERIALIZED (SELECT s.recording FROM loads s
        JOIN viewer_derived.loaded w ON w.recording=s.recording AND w.step='search' AND w.stamp=s.stamp
        JOIN viewer_derived.loaded v ON v.recording=s.recording AND v.step='{STEP}' AND v.stamp=s.stamp
        JOIN viewer_derived.loaded p ON p.recording=s.recording AND p.step='{PASSAGES}' AND p.stamp=s.stamp
        WHERE w.failed IS NULL AND v.failed IS NULL AND p.failed IS NULL AND p.at>=v.at AND v.at>=w.at)"""


async def status(conn: AsyncConnection) -> dict:
    """Read small copies live, including edits and readings ahead of the first refresh."""
    if await (await conn.execute("SELECT 1 FROM event OFFSET 1000 LIMIT 1")).fetchone() is None:
        return {"summary": False, "loading": False, "as_of": None}
    row = await (
        await conn.execute(
            f"""{await current(conn)}
        SELECT (SELECT count(*) FROM loads),(SELECT count(*) FROM valid),
            (SELECT count(*) FROM viewer_derived.loaded WHERE step IN ('{STEP}','{PASSAGES}')),
            (SELECT min(at)::text FROM viewer_derived.loaded JOIN valid USING(recording) WHERE step='{STEP}'),
            (SELECT count(DISTINCT recording) FROM loads s JOIN viewer_derived.loaded l USING(recording)
                WHERE l.step IN ('search','{STEP}','{PASSAGES}') AND l.failed=s.stamp)""".encode()
        )
    ).fetchone()
    assert row
    total, done, stored, oldest, failed = row
    return {
        "summary": True,
        "loading": total != done or stored != 2 * done,
        "as_of": oldest,
        "recordings": total,
        "counted": done,
        "failures": failed,
    }


async def _calls(conn: AsyncConnection, where: LiteralString) -> str:
    # Models and readings change independently of the recording. Include the indexed
    # text too, so a second pass sees the word worker catch up with the source.
    source = ""
    if await refresh.existing(conn, "radio.call_transcript"):
        source = """,(SELECT md5(string_agg(to_jsonb(m)::text,',' ORDER BY m.model)) FROM transcript_model m),
            (SELECT md5(string_agg(jsonb_build_array(h.model,h.state,h.loaded,h.text)::text,',' ORDER BY h.model))
                FROM transcript h WHERE h.event_key=e.event_key)"""
    # A recording starts with its own events. The periodic comparison starts
    # with calls, avoiding a pass over every control frame in the copy.
    calls = (
        "event e JOIN call c ON c.event_id=e.id"
        if where
        else "call c CROSS JOIN LATERAL (SELECT * FROM event WHERE id=c.event_id OFFSET 0) e"
    )
    return f"""SELECT r.uid recording,md5(string_agg(md5(concat_ws('|',e.id,c.status,c.mp3,
            {content.ENCRYPTED},s.transcript{source})),'' ORDER BY e.id)) stamp
        FROM {calls} JOIN recording r ON r.id=e.recording_id
        LEFT JOIN viewer_derived.search_item s ON s.recording=r.uid AND s.uid=e.uid AND s.event=e.id AND s.t=e.t
        WHERE e.kind='call' {where} GROUP BY r.uid"""


@refresh.step(STEP, depends=("search",))
async def _recording(conn: AsyncConnection, recording: UUID) -> None:
    values = {"recording": recording}
    for table in ("field", "parties", "gap", "call"):
        await conn.execute(
            f"DELETE FROM viewer_derived.coverage_{table} WHERE recording=%(recording)s".encode(),
            values,
        )
    where = "AND e.recording_id=(SELECT id FROM recording WHERE uid=%(recording)s)"
    loads = f"loads AS MATERIALIZED (SELECT * FROM ({await refresh._stamps(conn)}) all_loads WHERE recording=%(recording)s)"
    await conn.execute(
        f"INSERT INTO viewer_derived.coverage_call {await _calls(conn, where)}".encode(), values
    )
    await conn.execute(
        f"""WITH {loads}, fields AS ({await fields(conn, where)})
        INSERT INTO viewer_derived.coverage_field SELECT %(recording)s,x.* FROM ({COUNTS}) x""".encode(),
        values,
    )
    gaps = await conn.execute(
        f"""WITH {loads} INSERT INTO viewer_derived.coverage_gap
        SELECT %(recording)s,date_trunc('hour',e.t),{TEXT},count(*),array_agg(e.t)
        {JOIN} WHERE e.kind IN ('message','call') {where} GROUP BY 2,3""".encode(),
        values,
    )
    await conn.execute(
        """INSERT INTO viewer_derived.coverage_parties
        SELECT %(recording)s,e.t::date,x.parties,count(*) FROM event e
        CROSS JOIN LATERAL (SELECT array_agg(DISTINCT party_id ORDER BY party_id) parties
            FROM event_party WHERE event_id=e.id) x
        WHERE e.recording_id=(SELECT id FROM recording WHERE uid=%(recording)s)
        AND x.parties IS NOT NULL GROUP BY 2,3""",
        values,
    )
    # A recording removed before the upgrade may have no passage step stamp.
    # Its old coverage step still owns the removal of the last passage keys.
    if not gaps.rowcount:
        await meaning.collect(conn, recording, has_items=False)


@refresh.step(PASSAGES, depends=(STEP,))
async def _passages(conn: AsyncConnection, recording: UUID) -> None:
    # Gaps include every call and message, even those without searchable text.
    row = await (
        await conn.execute(
            "SELECT FROM viewer_derived.coverage_gap WHERE recording=%s LIMIT 1", (recording,)
        )
    ).fetchone()
    if row is not None:
        await meaning.collect(conn, recording, has_items=True)


@refresh.whole(MODELS)
async def _models(conn: AsyncConnection) -> None:
    if len(await refresh.existing(conn, "radio.embedding", "radio.embedding_model")) == 2:
        # The load worker and the independent comparison can coincide. Serialise
        # only writes to this small table, without making readers or loaders wait.
        await conn.execute("LOCK viewer_derived.coverage_model IN SHARE ROW EXCLUSIVE MODE")
        counts = await (
            await conn.execute("SELECT model,count(*) FROM embedding GROUP BY model")
        ).fetchall()
        old = await (
            await conn.execute("SELECT model,texts FROM viewer_derived.coverage_model")
        ).fetchall()
        if dict(counts) == dict(old):
            return
        await conn.execute("DELETE FROM viewer_derived.coverage_model")
        if counts:
            await conn.execute(
                """INSERT INTO viewer_derived.coverage_model(model,texts)
                SELECT * FROM unnest(%s::smallint[],%s::bigint[])""",
                tuple(map(list, zip(*counts, strict=True))),
            )


@refresh.on_change
async def _compare(db: Database) -> None:
    async with refresh.writing(db) as conn:
        if not await refresh.ready(conn):
            return
        # Keep the old stamp row for deletion detection. A null stamp schedules
        # just the changed recordings on the next ordinary worker tick. No global
        # refresh lock: a newer count committing meanwhile needs at most one extra pass.
        await conn.execute(
            f"""WITH calls AS ({await _calls(conn, "")}),
            changed AS (SELECT recording FROM calls c FULL JOIN viewer_derived.coverage_call v USING(recording)
                WHERE v.stamp IS DISTINCT FROM c.stamp)
            UPDATE viewer_derived.loaded v SET stamp=NULL WHERE v.step=%s AND v.stamp IS NOT NULL AND
            (v.recording IN (SELECT recording FROM changed) OR EXISTS(SELECT FROM viewer_derived.loaded w
                WHERE w.step='search' AND w.recording=v.recording AND w.at>v.at))""".encode(),
            (STEP,),
        )
    async with refresh.writing(db) as conn:
        await _models(conn)


@refresh.on_change
async def _embeddings(db: Database) -> None:
    async with refresh.writing(db) as conn:
        if await refresh.ready(conn):
            await _models(conn)


@jobs.every(60)
async def _follow(db: Database) -> None:
    # Calls and model eligibility have their own recording watermarks.
    refresh.beside("coverage", _embeddings, db)
