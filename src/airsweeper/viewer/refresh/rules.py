"""Check a recording once per load, after the search rows for that load are ready."""

from uuid import UUID

from psycopg import AsyncConnection

from airsweeper.viewer import refresh, rules
from airsweeper.viewer.edits import items
from airsweeper.viewer.refresh import search_items


async def _resolve(
    conn: AsyncConnection, recording: UUID, readers: list[rules.Rule]
) -> dict[str, list[str]]:
    """Find the least set of automatic tags supported by current matches.

    Run the real predicate and edit store in a savepoint, starting without the readers'
    previous outputs. Otherwise an old cycle can supply its own evidence forever. Only the
    final public keys for this recording leave the savepoint, never intermediate history.
    """
    async with conn.transaction(force_rollback=True):
        for rule in readers:
            off = rule | {"enabled": False}
            await rules.evaluate(conn, off, off, save=True, recording=recording)
        # Search has only positive tag predicates. Each item can gain at most one slot
        # per rule. Even in reverse dependency order, that bounds the number of passes.
        for _ in range(len(readers) + 1):
            changed = False
            for rule in readers:
                result = await rules.evaluate(conn, rule, rule, save=True, recording=recording)
                changed |= result["change"] is not None
            if not changed:
                break
        else:
            raise RuntimeError("Automatic tags did not settle.")
        rows = await conn.execute(
            """SELECT d.source,array_agg(i.key) FROM viewer.edit d JOIN viewer.item i ON d.item=i.id
            WHERE d.kind='tag' AND i.recording=%s AND d.source=ANY(%s) GROUP BY d.source""",
            (recording, [rule["id"] for rule in readers]),
        )
        found = {source: keys async for source, keys in rows}
    return found


STEP = "tag_rules_v3"


@refresh.step(STEP, depends=(search_items.STEP,))
async def apply(conn: AsyncConnection, recording: UUID) -> None:
    """Each changed rule writes one history entry. The refresh stamp commits with the tags."""
    if not await rules.saved(conn):
        return
    await rules.hold(conn)
    current = await refresh._stamp(conn, recording)
    if current is None:
        return
    # Follow moved edits (including refusals) before deciding which slots are empty.
    rows = await conn.execute("SELECT id FROM viewer.item WHERE recording=%s", (recording,))
    while batch := await rows.fetchmany(items.BATCH):
        await items.reconcile(conn, [number for (number,) in batch])
    # The search step commits separately. Catch up with intervening edits and moves
    # once, under both locks, even when the seeding rule itself is already up to date.
    await search_items.edits(conn)
    if not await (
        await conn.execute(
            "SELECT 1 FROM viewer_derived.loaded WHERE recording=%s AND step=%s AND stamp=%s",
            (recording, search_items.STEP, current),
        )
    ).fetchone():
        raise RuntimeError("Waiting for the search rows of this recording.")
    readers = []
    for rule in sorted(await rules.saved(conn), key=lambda one: one["id"]):
        given = rule["filter"]
        # Words can match a tag. Identity searches can find newly edited control frames.
        if rule["enabled"] and (
            given.keys() & {"tags", "words", "identities"} or "tag" in given.get("has", ())
        ):
            readers.append(rule)
        else:
            # Disabled rules can still own tags on items missing when they were turned off.
            await rules.evaluate(conn, rule, rule, save=True, recording=recording)
    if readers:
        found = await _resolve(conn, recording, readers)
        for rule in readers:
            await rules.evaluate(
                conn, rule, rule, save=True, recording=recording, resolved=found.get(rule["id"], [])
            )
