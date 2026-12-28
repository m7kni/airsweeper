"""The viewer's permission to use the shared text sender."""

import asyncio
import http.client
import re
from dataclasses import replace
from typing import Any
from uuid import UUID

import psycopg
from psycopg import AsyncConnection
from psycopg.rows import dict_row

from airsweeper import listen_embed as sender
from airsweeper.viewer import refresh
from airsweeper.viewer.api.changes import tables
from airsweeper.viewer.db import Database
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.query import Filter, match
from airsweeper.viewer.settings import Settings

BATCH = 100
SCAN = 2 * BATCH  # distinct new texts checked per estimate request
TYPES = ("pocsag", "flex", "dmr", "nxdn48", "nxdn96", "nfm", "marine-fm", "airband-am", "fusion")


async def settings(conn: AsyncConnection, config: Settings) -> dict[str, Any]:
    """Expose the allowance and permitted sources. The gateway address stays private."""
    server = config.embedding
    maximum = min(1_000_000, server["tokens_per_day"]) if server else 1_000_000
    options: dict[str, Any] = {
        "maximum": maximum,
        "enabled": False,
        "speech": False,
        "allowed": [],
        "daily": maximum,
        "revision": 0,
        "types": TYPES,
        "configured": False,
        "model": sender.MODEL,
        "dimensions": sender.DIMENSIONS,
        "price": float(sender.PRICE),
        "spent": 0,
        "dollars": 0,
        "left": float(sender.LIMIT),
    }
    if not await refresh.existing(conn, "radio.embedding_control"):
        return options
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT enabled,speech,allowed,daily,revision,gateway FROM radio.embedding_control"
        )
        row = await cur.fetchone()
        assert row is not None
    destination = row.pop("gateway")
    spend = await (await conn.execute(sender.SPEND)).fetchone()
    assert spend is not None
    dollars, today, _ = spend
    return {
        **options,
        **row,
        "configured": bool(server),
        "enabled": bool(server and row["enabled"] and destination == sender.gateway(server)),
        "daily": min(maximum, row["daily"]),
        "spent": int(today),
        "dollars": float(dollars),
        "left": float(max(0, sender.LIMIT - dollars)),
    }


async def configure(conn: AsyncConnection, config: Settings, asked: dict[str, Any]) -> None:
    """Serialise a change of policy with the next committed reservation."""
    enabled, speech, allowed, daily = (
        asked.get(k) for k in ("enabled", "speech", "allowed", "daily")
    )
    server = config.embedding
    if not server:
        raise Problem("off", "Set up the embedding server first.", 409)
    if not (
        isinstance(enabled, bool)
        and isinstance(speech, bool)
        and isinstance(allowed, list)
        and all(name in TYPES for name in allowed)
        and type(daily) is int
        and 1 <= daily <= min(1_000_000, server["tokens_per_day"])
    ):
        raise Problem("bad_settings", "Choose text types and a valid daily token limit.")
    await conn.execute("SELECT pg_advisory_xact_lock(%s)", (sender.LOCK,))
    await conn.execute(
        """UPDATE radio.embedding_control SET enabled=%s,speech=%s,
        allowed=%s,daily=%s,revision=revision+1,gateway=%s""",
        (enabled, speech, allowed, daily, sender.gateway(server)),
    )


async def send(config: Settings, options: dict, passages: dict, query: str | None = None):
    """Use the listener's autocommit sender off the event loop. Never forward provider errors."""
    if not config.edit_dsn or not config.embedding or not options["enabled"]:
        raise Problem("off", "Meaning search is off. Check coverage first.", 409)

    def run():
        with psycopg.connect(config.edit_dsn, autocommit=True, connect_timeout=3) as pg:
            pg.execute("SET statement_timeout='10s'")
            return sender.send(
                pg, config.embedding, passages, query=query, revision=options["revision"]
            )

    try:
        return await asyncio.to_thread(run)
    except sender.Refused as error:
        raise Problem("refused", str(error), 409) from error
    except (
        OSError,
        http.client.HTTPException,
        ValueError,
        KeyError,
        TypeError,
        OverflowError,
    ) as error:
        raise Problem(
            "unavailable", "Meaning search is unavailable. Exact and Fuzzy still work.", 503
        ) from error


# The search copy uses the first half of the digest as its UUID.
MODEL_ID = f"""(SELECT id FROM radio.embedding_model
    WHERE name='{sender.MODEL}' AND dimensions={sender.DIMENSIONS})"""
JOIN = f"""LEFT JOIN radio.embedding b ON b.model={MODEL_ID}
    AND b.text_hash=left(encode(x.digest,'hex'),32)::uuid AND vector_dims(b.vec)=1024
    LEFT JOIN radio.embedding_send s ON s.model={MODEL_ID}
    AND s.text_hash=left(encode(x.digest,'hex'),32)::uuid"""


async def cached(conn: AsyncConnection, query: str) -> str | None:
    """Opening an address can read a vector. Only Search may buy one."""
    row = await (
        await conn.execute(
            f"""SELECT vec::text FROM radio.embedding WHERE model={MODEL_ID}
        AND text_hash=left(encode(sha256(convert_to(%s,'UTF8')),'hex'),32)::uuid AND vector_dims(vec)=1024""",
            (query,),
        )
    ).fetchone()
    return row[0] if row else None


async def passages(
    conn: AsyncConnection,
    options: dict,
    *,
    recording: UUID | None = None,
    events: list[int] | None = None,
    candidates: dict[bytes, int] | None = None,
):
    """Recheck current source flags and original text, even on a hit in a previous load."""
    speech = options["speech"] and bool(await refresh.existing(conn, "radio.transcript"))
    found = match.Match(Filter(), None)
    found.add(f"p.name=ANY({found.value(options['allowed'])}::text[])")
    if recording is not None:
        found.add(f"r.uid={found.value(recording)}")
    if events is not None:
        found.add(f"e.id=ANY({found.value(events)}::bigint[])")
    distinct = ""
    if candidates is not None:
        # One call can have many readings. Only fetch the exact pairs in this slice.
        ids = found.value(list(candidates.values()))
        digests = found.value(list(candidates))
        found.add(f"(e.id,h.digest) IN (SELECT * FROM unnest({ids}::bigint[],{digests}::bytea[]))")
        distinct = "DISTINCT ON (e.id,h.digest)"
    raw = f"""SELECT {distinct} e.event_key,e.id,p.name,r.uid,e.fields,r.path,c.mp3,e.t,e.t::date AS day,
        a.text,a.field,h.digest {sender.source(speech, by_recording=recording is not None)} AND {found.where}"""
    # Counting a recording needs neither the sender's tables nor any tokenizer files.
    sql = (
        raw
        if recording is not None
        else f"""SELECT x.*,s.reserved AS updated,b.text_hash IS NOT NULL AS ready
        FROM ({raw}) x {JOIN} ORDER BY x.t DESC,x.id,x.field,x.digest"""
    )
    async with conn.cursor("passages", row_factory=dict_row) as cur:
        await cur.execute(sql.encode(), found.params)
        async for row in cur:
            if sender.safe(row):
                yield row


async def ranked(
    conn: AsyncConnection, options: dict, found: match.Match, vector: str, *, live: bool = False
):
    """Rank only eligible occurrences that fit the filter. Check the live text before display."""
    if live:
        # As on Coverage, small copies work before the first worker pass.
        keys = {(row["id"], row["digest"]) async for row in passages(conn, options)}
        if not keys:
            return [], False
        events, digests = zip(*keys, strict=True)
        source = f"unnest({found.value(list(events))}::bigint[],{found.value(list(digests))}::bytea[]) x(event,digest)"
    else:
        source = "viewer_derived.coverage_passage x"
        found.add(f"x.protocol=ANY({found.value(options['allowed'])}::text[])")
        found.add(f"(x.field='Message' OR {found.value(options['speech'])})")
    # Rank the smaller set of unique vectors once. Prefiltering a global nearest-neighbour
    # shortlist would lose the best result in a narrow time range or on a single receiver.
    # As a filter, the length check hides how many vectors there are and the join then
    # compares every pair. A vector of another length has no distance and counts as missing.
    sql = f"""WITH scores AS MATERIALIZED (
        SELECT text_hash,CASE WHEN vector_dims(vec)=1024
            THEN vec <=> {found.value(vector)}::halfvec END distance
        FROM radio.embedding WHERE model={MODEL_ID})
        SELECT x.event,x.digest,s.distance,bool_or(s.distance IS NULL) OVER () FROM {source}
        LEFT JOIN scores s ON s.text_hash=left(encode(x.digest,'hex'),32)::uuid
        JOIN radio.event e ON e.id=x.event JOIN radio.recording r ON r.id=e.recording_id
        WHERE {found.where or "TRUE"}
        ORDER BY s.distance NULLS LAST,e.t DESC,x.event,x.digest"""
    items = []
    partial = False
    async with conn.cursor("ranked") as cur:
        await cur.execute(sql.encode(), found.params)
        while rows := await cur.fetchmany(100):
            partial = rows[0][3]
            hits = [
                (event, digest)
                for event, digest, distance, _ in rows
                if distance is not None and distance < 1
            ]
            if hits:
                available = {
                    (row["id"], row["digest"]): row
                    async for row in passages(conn, options, events=[e for e, _ in hits])
                }
                for key in hits:
                    if row := available.get(key):
                        items.append(
                            {
                                "key": row["event_key"],
                                "recording": row["uid"].hex,
                                "date": str(row["day"]),
                                "field": row["field"],
                                "passage": row["text"],
                            }
                        )
                        if len(items) > 50:
                            return items, partial
            if rows[-1][2] is None or rows[-1][2] >= 1:
                break
    return items, partial


async def summary(conn: AsyncConnection, options: dict, position: tuple | None = None):
    """Use the worker's keys but read vector state live, including sends by the CLI."""
    fields = ["Message", "Transcript"] if options["speech"] else ["Message"]
    params = (options["allowed"], fields)
    source = f"""FROM viewer_derived.coverage_passage x {JOIN}
        WHERE x.protocol=ANY(%s::text[]) AND x.field=ANY(%s::text[])"""
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            f"""SELECT day::text,field,%s::text model,sum(items)::bigint possible,
            coalesce(sum(items) FILTER(WHERE b.text_hash IS NOT NULL),0)::bigint ready,
            coalesce(sum(items) FILTER(WHERE b.text_hash IS NULL AND s.reserved IS NOT NULL),0)::bigint failed,
            coalesce(sum(items) FILTER(WHERE b.text_hash IS NULL AND s.reserved IS NULL),0)::bigint waiting,
            max(s.reserved)::text updated {source} GROUP BY day,field ORDER BY day DESC,field""".encode(),
            (sender.MODEL, *params),
        )
        rows = await cur.fetchall()
    # Freeze arrivals. Seek *after* choosing the newest copy so an older copy
    # cannot reappear on every page. Tied times and multiple readings need both keys.
    seek = ""
    values = ()
    if position:
        marker, t, event, digest = position
        seek = "WHERE t<%s OR (t=%s AND (event,digest)>(%s,%s))"
        values = (t, t, event, digest)
    else:
        latest = await (await conn.execute("SELECT coalesce(max(id),0) FROM event")).fetchone()
        assert latest
        marker = latest[0]
    candidates = await (
        await conn.execute(
            f"""SELECT t,event,digest FROM (SELECT DISTINCT ON(x.digest) x.digest,x.event,x.t
        {source} AND b.text_hash IS NULL AND s.reserved IS NULL AND x.event<=%s
        ORDER BY x.digest,x.t DESC,x.event) q {seek} ORDER BY t DESC,event,digest LIMIT %s""".encode(),
            (*params, marker, *values, SCAN + 1),
        )
    ).fetchall()
    following = (marker, *candidates[SCAN - 1]) if len(candidates) > SCAN else None
    return rows, {digest: event for _, event, digest in candidates[:SCAN]}, following


async def find(
    db: Database, config: Settings, typed: Filter, filters: Filter, consent: bool
) -> dict[str, Any]:
    """Only unqualified words may leave the viewer. Links can reuse an existing vector."""
    from airsweeper.viewer.refresh import coverage

    query = " ".join(word.text for word in typed.words if not word.place)
    if not query.strip() or not re.fullmatch(r"[a-zA-Z ]{1,500}", query):
        raise Problem(
            "words", "Enter ordinary words for meaning search. Use Exact for numbers or codes."
        )
    given = replace(typed, words=tuple(word for word in typed.words if word.place)).join(filters)
    async with tables(db.read()) as conn:
        options = await settings(conn, config)
        await match.compile(conn, given)
        vector = await cached(conn, query) if options["enabled"] else None
    if not vector:
        if not consent:
            tokens = await asyncio.to_thread(sender.tokens, query) if options["enabled"] else 0
            return {**options, "words": len(query.split()), "tokens": tokens, "query": query}
        _, vector = await send(config, options, {}, query)
    async with tables(db.read()) as conn:
        await conn.execute("SET LOCAL jit=off")
        if (await settings(conn, config))["revision"] != options["revision"]:
            raise Problem("changed", "The settings changed. Check coverage again.", 409)
        found = await match.compile(conn, given)
        status = await coverage.status(conn)
        items, partial = await ranked(conn, options, found, vector, live=not status["summary"])
        return {
            "items": items[:50],
            "more": len(items) > 50,
            "partial": partial or status["loading"],
            "period": {key: value for key, value in given.json().items() if key in ("from", "to")},
        }
