"""Check a recording once per load, after the search rows for that load are ready."""

from uuid import UUID

from psycopg import AsyncConnection, errors

from airsweeper.viewer import content, refresh, rules
from airsweeper.viewer.edits import items, store
from airsweeper.viewer.refresh import search_items

STEP = "tag_rules_v3"


async def _revision(conn: AsyncConnection) -> tuple:
    """Edits commit in change order. Undo and redo advance attempts instead.

    Replacing search rows (including new transcripts) gives them fresh ids.
    """
    row = await (
        await conn.execute(
            """SELECT (SELECT max(id) FROM viewer.change),
                (SELECT sum(changed) FROM viewer.attempt),
                (SELECT max(id) FROM viewer_derived.search_item)"""
        )
    ).fetchone()
    assert row
    return row


async def _reconcile(conn: AsyncConnection, recording: UUID) -> None:
    rows = await conn.execute("SELECT id FROM viewer.item WHERE recording=%s", (recording,))
    while batch := await rows.fetchmany(items.BATCH):
        await items.reconcile(conn, [number for (number,) in batch])


async def _moves(conn: AsyncConnection, recording: UUID) -> dict[int, str]:
    """Preview key moves, including refusals. Roll back any link lock before scanning."""
    rows = await conn.execute(
        """SELECT i.id FROM viewer.item i WHERE i.recording=%s AND i.state='linked'
        AND NOT EXISTS(SELECT FROM event e
            WHERE e.recording_id=(SELECT id FROM recording WHERE uid=i.recording)
            AND e.uid=left(i.key,32)::uuid AND e.event_key=i.key OFFSET 0)""",
        (recording,),
    )
    missing = [number async for (number,) in rows]
    if not missing:
        return {}
    async with conn.transaction(force_rollback=True):
        await store.lock(conn)
        await _reconcile(conn, recording)
        rows = await conn.execute(
            "SELECT id,key FROM viewer.item WHERE id=ANY(%s) AND state='linked'", (missing,)
        )
        return {number: key async for number, key in rows}


def _trial(query: bytes) -> bytes:
    """Run the shared predicate against private slots, never locking an owner's edit.

    Only the compiler's SQL template is changed. All filter values stay parameters.
    """
    return query.replace(b"viewer.item ", b"pg_temp.rule_item ").replace(
        b"viewer.edit ", b"pg_temp.rule_edit "
    )


async def _slots(
    conn: AsyncConnection, recording: UUID, sources: list[str], moves: dict[int, str]
) -> None:
    """Start without automatic outputs so a cycle cannot supply its own evidence."""
    await conn.execute(
        """CREATE TEMP TABLE rule_item ON COMMIT DROP AS
        SELECT * FROM viewer.item WHERE recording=%s""",
        (recording,),
    )
    if moves:
        await conn.execute(
            """UPDATE rule_item i SET key=m.key FROM unnest(%s::bigint[],%s::text[]) m(id,key)
            WHERE i.id=m.id""",
            (list(moves), list(moves.values())),
        )
    await conn.execute("CREATE UNIQUE INDEX ON rule_item(key,recording)")
    await conn.execute(
        """CREATE TEMP TABLE rule_edit ON COMMIT DROP AS
        SELECT d.* FROM viewer.edit d JOIN rule_item i ON d.item=i.id
        WHERE NOT (d.kind='tag' AND d.source=ANY(%s))""",
        (sources,),
    )
    await conn.execute("CREATE INDEX ON rule_edit(item)")


async def _visibility(conn: AsyncConnection, recording: UUID) -> None:
    """A first or last edit can add or remove a control frame's indexed text.

    The predicate reads tags, notes and names directly. Only row membership needs
    to follow the trial slots. Any index writes roll back with the temporary tables.
    """
    here = b" AND " + search_items._HERE.encode()
    wanted = _trial(search_items._EDITED.encode()) + here + b" AND v.recording=%(recording)s"
    await conn.execute(
        b"""DELETE FROM viewer_derived.search_item WHERE recording=%(recording)s
        AND kind IN ('frame','signal') AND event NOT IN (SELECT id FROM ("""
        + search_items._WORTH.encode()
        + here
        + b" UNION ALL "
        + wanted
        + b") AS visible)",
        {"recording": recording},
    )
    await conn.execute(
        b"WITH wanted AS MATERIALIZED ("
        + wanted
        + b""" AND NOT EXISTS (SELECT FROM viewer_derived.search_item s
            WHERE s.recording=%(recording)s AND s.event=e.id)) """
        + (await search_items._insert(conn)).encode(),
        {"recording": recording} | content.SHORT_PARAMS,
    )


async def _project(
    conn: AsyncConnection, recording: UUID, rule: rules.Rule, keys: set[str]
) -> None:
    # Temporary items use negative event ids so they cannot collide with real items.
    tag = await store.tag(conn, rule["tag"])
    await conn.execute(
        """INSERT INTO rule_item(id,key,recording,kind,freq_hz,t,event)
        SELECT -e.id,e.event_key,r.uid,e.kind::text,e.freq_hz,e.t,e.id
        FROM recording r JOIN event e ON e.recording_id=r.id
        WHERE e.recording_id=(SELECT id FROM recording WHERE uid=%s)
            AND e.event_key=ANY(%s) ON CONFLICT DO NOTHING""",
        (recording, list(keys)),
    )
    await conn.execute(
        """INSERT INTO rule_edit(kind,subject,source,item,value)
        SELECT 'tag',%s,%s,id,'{}'::jsonb FROM rule_item WHERE key=ANY(%s)""",
        (tag, rule["id"], list(keys)),
    )


async def _matches(
    conn: AsyncConnection, recording: UUID, rule: rules.Rule, *, trial: bool
) -> set[str]:
    query, params = await rules._plan(conn, rule, recording, None)
    async with conn.cursor(name="rule_matches") as cursor:
        await cursor.execute(_trial(query) if trial else query, params)
        # The shared plan also returns old slots and refusals. Neither is a new hit.
        return {key async for key, _, _, _, _, hit, *_, veto in cursor if hit and not veto}


async def _resolve(
    conn: AsyncConnection, recording: UUID, saved: list[rules.Rule], moves: dict[int, str]
) -> dict[str, set[str]]:
    """Solve positive tag dependencies before taking the write locks."""
    found: dict[str, set[str]] = {rule["id"]: set() for rule in saved}
    enabled = [rule for rule in saved if rule["enabled"]]
    if not enabled:
        return found
    filters = [rule["filter"] for rule in enabled]
    indexed = any(given.keys() & {"words", "identities"} for given in filters)
    dependent = indexed or any(
        "tags" in given or "tag" in given.get("has", ()) for given in filters
    )
    if not dependent and not moves:
        for rule in enabled:
            found[rule["id"]] = await _matches(conn, recording, rule, trial=False)
        return found
    async with conn.transaction(force_rollback=True):
        await conn.execute("SET LOCAL lock_timeout='100ms'")
        await _slots(conn, recording, list(found), moves)
        if indexed:
            await _visibility(conn, recording)
        # Each item can gain at most one slot per rule, even in reverse dependency order.
        for _ in range(len(enabled) + 1):
            grew = False
            for rule in enabled:
                hits = await _matches(conn, recording, rule, trial=True)
                known = found[rule["id"]]
                if extra := hits - known:
                    await _project(conn, recording, rule, extra)
                    if indexed:
                        await _visibility(conn, recording)
                    known.update(extra)
                    grew = True
            if not grew:
                return found
        raise RuntimeError("Automatic tags did not settle.")


@refresh.step(STEP, depends=(search_items.STEP,))
async def apply(conn: AsyncConnection, recording: UUID) -> None:
    """Each changed rule writes one history entry. The refresh stamp commits with the tags."""
    before = await _revision(conn)
    saved = sorted(await rules.saved(conn), key=lambda rule: rule["id"])
    if not saved:
        return
    if not any(rule["enabled"] for rule in saved) and not await refresh._value(
        conn,
        """SELECT 1 FROM viewer.edit d JOIN viewer.item i ON d.item=i.id
        WHERE d.kind='tag' AND i.recording=%s AND d.source=ANY(%s) LIMIT 1""",
        (recording, [rule["id"] for rule in saved]),
    ):
        return
    current = await refresh._stamp(conn, recording)
    if current is None:
        return
    ready = "SELECT 1 FROM viewer_derived.loaded WHERE recording=%s AND step=%s AND stamp=%s"
    load = (recording, search_items.STEP, current)
    if not await refresh._value(conn, ready, load):
        raise RuntimeError("Waiting for the search rows of this recording.")
    moves = await _moves(conn, recording)
    try:
        found = await _resolve(conn, recording, saved, moves)
    except (errors.LockNotAvailable, errors.DeadlockDetected) as error:
        raise refresh._Moved from error
    except errors.UniqueViolation as error:
        # The search worker may have inserted the same newly visible row meanwhile.
        if await _revision(conn) != before:
            raise refresh._Moved from error
        raise
    await rules.hold(conn)
    if await refresh._stamp(conn, recording) != current or await _revision(conn) != before:
        raise refresh._Moved
    await _reconcile(conn, recording)
    await search_items.edits(conn)
    # Catching up after a restored edit history can invalidate the search rows.
    if not await refresh._value(conn, ready, load):
        raise refresh._Moved
    for rule in saved:
        await rules.evaluate(
            conn, rule, rule, save=True, recording=recording, resolved=list(found[rule["id"]])
        )
