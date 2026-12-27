"""Check a recording once per load, after the search rows for that load are ready."""

from uuid import UUID

from psycopg import AsyncConnection

from airsweeper.viewer import refresh, rules
from airsweeper.viewer.edits import items
from airsweeper.viewer.refresh.search_items import STEP


@refresh.step("tag_rules")
async def apply(conn: AsyncConnection, recording: UUID) -> None:
    """Each changed rule writes one history entry. The refresh stamp commits with the tags."""
    if not await rules.saved(conn):
        return
    await rules.hold(conn)
    current = await refresh._stamp(conn, recording)
    if current is None:
        return
    if not await (
        await conn.execute(
            "SELECT 1 FROM viewer_derived.loaded WHERE recording=%s AND step=%s AND stamp=%s",
            (recording, STEP, current),
        )
    ).fetchone():
        raise RuntimeError("Waiting for the search rows of this recording.")
    # Follow moved edits (including refusals) before deciding which slots are empty.
    rows = await conn.execute("SELECT id FROM viewer.item WHERE recording=%s", (recording,))
    while batch := await rows.fetchmany(items.BATCH):
        await items.reconcile(conn, [number for (number,) in batch])
    # A disabled rule can still own a tag on an item that was missing when it was turned off.
    for rule in await rules.saved(conn):
        await rules.evaluate(conn, rule, rule, save=True, recording=recording)
