"""The viewer's permission to use the shared text sender."""

import asyncio
import http.client
import re
from dataclasses import replace
from typing import Any
from uuid import UUID, uuid4

import psycopg
from psycopg import AsyncConnection
from psycopg.rows import dict_row

from airsweeper import listen_embed as sender
from airsweeper.viewer import files, paging, refresh
from airsweeper.viewer.api.changes import tables
from airsweeper.viewer.db import Database
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.query import Filter, match, search
from airsweeper.viewer.query.walk import Place
from airsweeper.viewer.settings import Settings

BATCH = 100
SCAN = 2 * BATCH  # distinct new texts checked per estimate request
_PAGE_DIGESTS = 100_000  # bound retained passage keys across all continuation snapshots
TYPES = ("pocsag", "flex", *sorted(files.AUDIBLE))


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
        "model": server["model"] if server else sender.MODEL,
        "dimensions": server["dimensions"] if server else sender.DIMENSIONS,
        "price": float(server["price_per_million"] if server else sender.PRICE),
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


def _join(name: str, dimensions: str) -> str:
    """The search copy uses the first half of the digest as its UUID."""
    return f"""LEFT JOIN radio.embedding_model m ON m.name={name} AND m.dimensions={dimensions}
        LEFT JOIN radio.embedding b ON b.model=m.id
        AND b.text_hash=left(encode(x.digest,'hex'),32)::uuid AND vector_dims(b.vec)=m.dimensions
        LEFT JOIN radio.embedding_send s ON s.model=m.id
        AND s.text_hash=left(encode(x.digest,'hex'),32)::uuid"""


async def cached(
    conn: AsyncConnection,
    query: str,
    model: str = sender.MODEL,
    dimensions: int = sender.DIMENSIONS,
) -> str | None:
    """Opening an address can read a vector. Only Search may buy one."""
    row = await (
        await conn.execute(
            """SELECT vec::text FROM radio.embedding WHERE model=(
            SELECT id FROM radio.embedding_model WHERE name=%s AND dimensions=%s)
        AND text_hash=left(encode(sha256(convert_to(%s,'UTF8')),'hex'),32)::uuid AND vector_dims(vec)=%s""",
            (model, dimensions, query, dimensions),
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
    vector_state: bool = True,
    selected: match.Match | None = None,
):
    """Recheck current source flags and original text, optionally without the vector ledger."""
    speech = options["speech"] and bool(await refresh.existing(conn, "radio.transcript"))
    found = match.Match(Filter(), None)
    if selected is not None and selected.where:
        # Apply the caller's compiled filter inside the source query so a narrow
        # search does not read, validate or retain unrelated passages.
        names = {name: found.value(value) for name, value in selected.params.items()}
        condition = re.sub(r"%\(([^)]+)\)s", lambda ref: names[ref.group(1)], selected.where)
        found.add(f"({condition})")
    found.add(f"p.name=ANY({found.value(options['allowed'])}::text[])")
    if recording is not None:
        found.add(f"r.uid={found.value(recording)}")
    if events is not None:
        found.add(f"d.event_id=ANY({found.value(events)}::bigint[])")
    distinct = ""
    if candidates is not None:
        # One call can have many readings. Only fetch the exact pairs in this slice.
        ids = found.value(list(candidates.values()))
        digests = found.value(list(candidates))
        found.add(f"d.event_id=ANY({ids}::bigint[])")
        found.add(f"(e.id,h.digest) IN (SELECT * FROM unnest({ids}::bigint[],{digests}::bytea[]))")
        distinct = "DISTINCT ON (e.id,h.digest)"
    local = not options.get("price", sender.PRICE)
    raw = f"""SELECT {distinct} e.event_key,e.id,p.name,r.uid,e.fields,r.path,c.mp3,e.freq_hz,e.t,e.t::date AS day,
        a.text,a.field,h.digest {sender.source(speech, by_recording=recording is not None, local=local)} AND {found.where}"""
    # Counting a recording needs neither the sender's tables nor any tokenizer files.
    sql = (
        raw
        if recording is not None or not vector_state
        else f"""SELECT x.*,s.reserved AS updated,b.text_hash IS NOT NULL AS ready
        FROM ({raw}) x {_join(found.value(options["model"]), found.value(options["dimensions"]))}
        ORDER BY x.t DESC,x.id,x.field,x.digest"""
    )
    async with conn.cursor("passages", row_factory=dict_row) as cur:
        await cur.execute(sql.encode(), found.params)
        async for row in cur:
            if sender.safe(row, local=local):
                yield row


def _result(rows: list[dict]) -> dict:
    """One hearing per event, even if several models made the same transcript."""
    rows.sort(key=lambda row: (row["t"], row["id"]), reverse=True)
    latest = rows[0]
    hearings = [
        {
            "key": row["event_key"],
            "recording": row["uid"].hex,
            "t": paging.stamp(row["t"]),
            "freq_hz": row["freq_hz"],
            "field": row["field"],
            "type": row["name"],
        }
        for row in rows
    ]
    return {
        "key": latest["event_key"],
        "recording": latest["uid"].hex,
        "date": str(latest["day"]),
        "field": latest["field"],
        "passage": latest["text"],
        "passage_id": latest["digest"].hex(),
        "count": len(hearings),
        "first": hearings[-1]["t"],
        "last": hearings[0]["t"],
        "channels": sorted({row["freq_hz"] for row in rows}),
        "hearings": hearings,
    }


async def ranked(
    conn: AsyncConnection,
    options: dict,
    found: match.Match,
    vector: str,
    *,
    query: str | None = None,
    seen: tuple[bytes, ...] = (),
    live: bool = False,
):
    """Page distinct texts and check that each hearing is still eligible."""
    live = live or not options.get("price", sender.PRICE)
    if live:
        keys = {
            (row["id"], row["digest"], row["t"])
            async for row in passages(conn, options, selected=found)
        }
        if not keys:
            return [], False, None
        events, digests, times = zip(*keys, strict=True)
        source = f"""unnest({found.value(list(events))}::bigint[],{found.value(list(digests))}::bytea[],
            {found.value(list(times))}::timestamptz[]) x(event,digest,t)"""
    else:
        source = "viewer_derived.coverage_passage x"
    # The coverage worker only records messages and calls. With no filters its
    # keys suffice, so a broad search need not visit every frame in the archive.
    if found.filter == Filter():
        where = f"x.event<={found.value(found.marker)}" if found.marker is not None else "TRUE"
    else:
        source += (
            " CROSS JOIN LATERAL (SELECT * FROM radio.event WHERE id=x.event OFFSET 0) e"
            " JOIN radio.recording r ON r.id=e.recording_id"
        )
        where = found.where
    if not live:
        where += f""" AND x.protocol=ANY({found.value(options["allowed"])}::text[])
            AND (x.field='Message' OR {found.value(options["speech"])})"""
    # Documents are keyed by hearing, not passage: messages can have a time
    # prefix and a call can have several readings. Only count each text once.
    dimensions = int(options["dimensions"])
    model = f"""(SELECT id FROM radio.embedding_model
        WHERE name={found.value(options["model"])} AND dimensions={dimensions})"""
    lexical = "SELECT NULL::bigint event_id, NULL::real relevance WHERE false"
    check_text = ""
    if query:
        terms = found.value(query)
        lexical = f"""SELECT d.event_id,pdb.score(d.id) relevance FROM radio.document d
            WHERE d.text &&& {terms} AND d.event_id IN (SELECT event FROM eligible)"""
        # The index combines transcripts with model labels. Do not award a
        # word match to a different reading or to a stripped routing prefix.
        speech = options["speech"] and bool(await refresh.existing(conn, "radio.transcript"))
        check_text = f"""WHERE EXISTS (SELECT {sender.source(speech, local=not options.get("price", sender.PRICE))}
            AND d.event_id=eligible.event AND h.digest=eligible.digest
            AND regexp_split_to_array(lower(a.text),'[^[:alnum:]]+') @>
                array_remove(regexp_split_to_array(lower({terms}),'[^[:alnum:]]+'),''))"""
    groups = f"""eligible AS MATERIALIZED (
        SELECT x.digest,x.t,x.event FROM {source} WHERE {where}),
        groups AS MATERIALIZED (
        SELECT digest,left(encode(digest,'hex'),32)::uuid text_hash,
            max(t) newest,array_agg(event) events FROM eligible GROUP BY digest),
        documents AS MATERIALIZED ({lexical}),
        matches AS (
            SELECT digest,max(relevance) best FROM documents JOIN eligible ON event=event_id
            {check_text} GROUP BY digest),
        -- Limit distinct eligible passages, not hearings. A frequent repeat
        -- or a passage still waiting for a vector must not take another slot.
        top_words AS (
            SELECT digest,best FROM matches WHERE EXISTS (
                SELECT FROM radio.embedding b WHERE b.model={model}
                AND b.text_hash=left(encode(matches.digest,'hex'),32)::uuid
                AND vector_dims(b.vec)={dimensions} OFFSET 0)
            ORDER BY best DESC,digest DESC LIMIT 200),
        words AS MATERIALIZED (
            SELECT digest,rank() OVER (ORDER BY best DESC) AS position FROM top_words)"""
    asked = f"{found.value(vector)}::halfvec({dimensions})"
    # Weighted reciprocal rank fusion. Keep the unbounded tail in cosine
    # order for More, and use the same tie breaks on both paths. Only a
    # passage with a vector may surface, even when the words match.
    # A deletion changes reciprocal ranks, even for an unchanged digest.
    # A replacement can also move an earlier hit behind the boundary. Keep
    # the returned prefix by identity, not by any one hearing or its score.
    seek = ""
    if seen:
        seek = f"""WHERE NOT EXISTS (SELECT FROM unnest({found.value(list(seen))}::bytea[]) shown(key)
            WHERE shown.key=fused.digest)"""
    fusion = f"""semantic AS MATERIALIZED (
            SELECT digest,row_number() OVER (ORDER BY distance,newest DESC,digest DESC) AS position
            FROM scores WHERE distance<1 ORDER BY distance,newest DESC,digest DESC LIMIT 52),
        fused AS (
            SELECT digest,newest,events,distance,
                coalesce(0.68/(60+words.position),0)+coalesce(0.32/(60+semantic.position),0) score
            FROM scores LEFT JOIN words USING(digest) LEFT JOIN semantic USING(digest)
            WHERE distance<1 OR (distance IS NOT NULL AND words.position IS NOT NULL))
        SELECT digest,newest,events,missing FROM coverage
        LEFT JOIN (SELECT * FROM fused {seek}) page ON true
        ORDER BY score DESC,distance,newest DESC,digest DESC"""
    # Match the dimension-specific partial indexes in the search copy.
    if not seen:
        await conn.execute("SET LOCAL hnsw.iterative_scan=strict_order")
        # Membership filters the ordered scan. IS TRUE keeps it a subplan, not a join.
        # HNSW can miss neighbours even when the returned distances are well
        # separated. For up to 1024 eligible texts (2 MiB of half vectors),
        # fill every gap by primary key before sorting. For broader searches
        # keep the indexed page and its lookahead unless distances nearly tie.
        # Materialise candidates so a nested loop cannot repeat the point
        # lookups for every group when the planner underestimates the filter.
        sql = f"""WITH {groups}, nearest AS MATERIALIZED (
            SELECT b.text_hash,(b.vec::halfvec({dimensions})) <=> {asked} AS distance
            FROM radio.embedding b WHERE b.model={model} AND vector_dims(b.vec)={dimensions}
            AND (b.text_hash IN (SELECT text_hash FROM groups)) IS TRUE
            ORDER BY distance LIMIT 52),
        bounded AS (SELECT NOT EXISTS (SELECT FROM groups OFFSET 1024)),
        candidates AS MATERIALIZED (
            SELECT text_hash,distance FROM nearest
            UNION ALL
            SELECT g.text_hash,(
                SELECT b.vec <=> {asked} FROM radio.embedding b WHERE b.text_hash=g.text_hash
                    AND b.model={model} AND vector_dims(b.vec)={dimensions})
            FROM groups g WHERE ((SELECT * FROM bounded) OR g.digest IN (SELECT digest FROM words))
                AND g.text_hash NOT IN (SELECT text_hash FROM nearest)),
        coverage AS (SELECT EXISTS(SELECT FROM groups g WHERE NOT EXISTS(
                    SELECT FROM radio.embedding b WHERE b.text_hash=g.text_hash
                    AND b.model={model} AND vector_dims(b.vec)={dimensions} OFFSET 0)) missing),
        scores AS MATERIALIZED (
            SELECT digest,newest,events,distance FROM candidates JOIN groups USING(text_hash)
            WHERE (SELECT * FROM bounded) OR NOT EXISTS (
                SELECT FROM (SELECT distance,lag(distance) OVER (ORDER BY distance) AS prior
                    FROM nearest) pairs WHERE distance - prior < 1.2e-7)), {fusion}"""
        page = await _ranked_page(conn, options, found, sql)
        if page[2] is not None:
            return page

    # An approximate scan can run short, including after a source went private.
    # Rank the filtered set exactly before returning a short page. Continuations
    # also use the exact path so a new approximate scan cannot exhaust the tail.
    sql = f"""WITH {groups}, scores AS MATERIALIZED (
        SELECT digest,newest,events,CASE WHEN vector_dims(b.vec)={dimensions}
            THEN b.vec <=> {asked} END AS distance
        FROM groups LEFT JOIN radio.embedding b ON b.text_hash=groups.text_hash AND b.model={model}),
        coverage AS (SELECT EXISTS(SELECT FROM scores WHERE distance IS NULL) missing), {fusion}"""
    return await _ranked_page(conn, options, found, sql)


async def _ranked_page(conn: AsyncConnection, options: dict, found: match.Match, sql: str):
    items = []
    partial = False
    shown: list[bytes] = []
    async with conn.cursor("ranked") as cur:
        await cur.execute(sql.encode(), found.params)
        while rows := await cur.fetchmany(51):
            partial = rows[0][3]
            if rows[0][0] is None:  # Coverage without a single matching passage.
                break
            hits = [(digest, t, events) for digest, t, events, _ in rows]
            ids = {event for _, _, events in hits for event in events}
            available = {
                (row["id"], row["digest"]): row
                async for row in passages(conn, options, events=list(ids))
            }
            for digest, t, events in hits:
                current = [
                    available[event, digest]
                    for event in set(events)
                    if (event, digest) in available
                ]
                if current:
                    if len(items) == 50:
                        return items, partial, (Place(t, uuid4()), tuple(shown))
                    items.append(_result(current))
                    shown.append(digest)
    return items, partial, None


async def _live_summary(conn: AsyncConnection, options: dict, position: tuple | None):
    """Local endpoints use the same live eligibility as their writer, not the paid projection."""
    # Freeze arrivals before choosing each digest's newest waiting hearing, as the
    # paid summary does. A later copy must not displace its older eligible event.
    if position is None:
        latest = await (await conn.execute("SELECT coalesce(max(id),0) FROM event")).fetchone()
        assert latest
        marker = latest[0]
    else:
        marker = position[0]
    groups: dict[tuple, dict] = {}
    waiting: dict[bytes, tuple] = {}
    async for part in passages(conn, options):
        key = (part["day"], part["field"])
        row = groups.setdefault(
            key,
            {
                "day": str(part["day"]),
                "field": part["field"],
                "model": options["model"],
                "possible": 0,
                "ready": 0,
                "failed": 0,
                "waiting": 0,
                "updated": None,
            },
        )
        state = "ready" if part["ready"] else "failed" if part["updated"] else "waiting"
        row["possible"] += 1
        row[state] += 1
        if part["updated"] and (row["updated"] is None or part["updated"] > row["updated"]):
            row["updated"] = part["updated"]
        if state == "waiting" and part["id"] <= marker:
            candidate = (part["t"], part["id"], part["digest"])
            previous = waiting.get(part["digest"])
            if previous is None or candidate[:2] > previous[:2]:
                waiting[part["digest"]] = candidate
    rows = sorted(groups.values(), key=lambda row: row["field"])
    rows.sort(key=lambda row: row["day"], reverse=True)
    for row in rows:
        row["updated"] = str(row["updated"]) if row["updated"] is not None else None

    candidates = list(waiting.values())
    if position:
        _, t, event, digest = position
        candidates = [
            row
            for row in candidates
            if row[0] < t or (row[0] == t and (row[1], row[2]) > (event, digest))
        ]
    # Match the seek predicate above and the paid summary: newest time first,
    # then increasing event and digest at the same time.
    candidates.sort(key=lambda row: (row[1], row[2]))
    candidates.sort(key=lambda row: row[0], reverse=True)
    following = (marker, *candidates[SCAN - 1]) if len(candidates) > SCAN else None
    return rows, {digest: event for _, event, digest in candidates[:SCAN]}, following


async def summary(conn: AsyncConnection, options: dict, position: tuple | None = None):
    """Use the worker's keys but read vector state live, including sends by the CLI."""
    if not options.get("price", sender.PRICE):
        return await _live_summary(conn, options, position)
    fields = ["Message", "Transcript"] if options["speech"] else ["Message"]
    params = (options["model"], options["dimensions"], options["allowed"], fields)
    source = f"""FROM viewer_derived.coverage_passage x {_join("%s", "%s")}
        WHERE x.protocol=ANY(%s::text[]) AND x.field=ANY(%s::text[])"""
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            f"""SELECT day::text,field,%s::text model,sum(items)::bigint possible,
            coalesce(sum(items) FILTER(WHERE b.text_hash IS NOT NULL),0)::bigint ready,
            coalesce(sum(items) FILTER(WHERE b.text_hash IS NULL AND s.reserved IS NOT NULL),0)::bigint failed,
            coalesce(sum(items) FILTER(WHERE b.text_hash IS NULL AND s.reserved IS NULL),0)::bigint waiting,
            max(s.reserved)::text updated {source} GROUP BY day,field ORDER BY day DESC,field""".encode(),
            (options["model"], *params),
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
    db: Database,
    config: Settings,
    typed: Filter,
    filters: Filter,
    consent: bool,
    after: str | None = None,
    *,
    hybrid: bool = True,
    pages: dict[str, tuple[bytes, ...]],
) -> dict[str, Any]:
    """Only unqualified words may leave the viewer. Links can reuse an existing vector."""
    from airsweeper.viewer.refresh import coverage

    query = " ".join(word.text for word in typed.words if not word.place)
    if not re.fullmatch(r"(?:[^\W_]|[ '\u2019-]){1,500}", query):
        raise Problem("words", "Use letters, numbers, spaces, hyphens or apostrophes.")
    given = replace(typed, words=tuple(word for word in typed.words if word.place)).join(filters)
    async with tables(db.read()) as conn:
        options = await settings(conn, config)
        purpose = f"meaning:{options['revision']}:{hybrid}:{query}"
        if after is not None and not isinstance(after, str):
            raise Problem("bad_page", "Use the continuation from the previous page.")
        token = search._Token.open(after, purpose, given) if after else None
        seen = pages.get(after) if after else ()
        if seen is None:
            raise Problem("list_expired", "This list has expired. Start the search again.", 410)
        await match.compile(conn, given)
        vector = (
            await cached(conn, query, options["model"], options["dimensions"])
            if options["enabled"]
            else None
        )
    if not vector:
        if token:
            raise Problem("changed", "Start this search again.", 409)
        if not consent:
            tokens = (
                await asyncio.to_thread(sender.count_tokens, query, options["price"])
                if options["enabled"]
                else 0
            )
            return {**options, "words": len(query.split()), "tokens": tokens, "query": query}
        _, vector = await send(config, options, {}, query)
    async with tables(db.read()) as conn:
        await conn.execute("SET LOCAL jit=off")
        if (await settings(conn, config))["revision"] != options["revision"]:
            raise Problem("changed", "The settings changed. Check coverage again.", 409)
        if token:
            marker = token.marker
        else:
            row = await (await conn.execute("SELECT coalesce(max(id),0) FROM event")).fetchone()
            assert row
            marker = row[0]
        found = await match.compile(conn, given, marker)
        status = await coverage.status(conn)
        items, partial, last = await ranked(
            conn,
            options,
            found,
            vector,
            query=query if hybrid else None,
            seen=seen,
            live=not status["summary"],
        )
        following = None
        if last:
            # Only digests stay in this viewer, never text. Independent
            # snapshots let Back and concurrent requests reuse a cursor.
            place, shown = last
            if len(seen) + len(shown) > _PAGE_DIGESTS:
                raise Problem("list_expired", "Narrow this search and start again.", 410)
            following = search._Token(marker, place).seal(purpose, given)
            pages[following] = seen + shown
            while len(pages) > 64 or sum(map(len, pages.values())) > _PAGE_DIGESTS:
                del pages[next(iter(pages))]
        return {
            "items": items,
            "more": following is not None,
            "after": following,
            "partial": partial or status["loading"],
            "period": {key: value for key, value in given.json().items() if key in ("from", "to")},
        }
