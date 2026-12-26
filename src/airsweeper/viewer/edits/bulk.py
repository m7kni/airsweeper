"""Change a frozen list of items, or undo a large change, as a background job."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, LiteralString
from uuid import UUID

from psycopg import AsyncConnection

from airsweeper.viewer import jobs
from airsweeper.viewer.edits import items, store
from airsweeper.viewer.errors import Problem

_GONE = "This item is not in the search copy now."


async def freeze(
    conn: AsyncConnection, where: LiteralString, params: Mapping[str, Any] | None = None
) -> tuple[UUID, int]:
    """Write down which items match now. "where" is SQL as for paging.page().

    One statement reads them all, so an item that is loaded meanwhile is either in or out for good.
    """
    row = await (
        await conn.execute(
            f"""WITH made AS (INSERT INTO viewer.selection(items) VALUES(0) RETURNING id),
            found AS (INSERT INTO viewer.selection_item(selection,place,key,recording)
                SELECT made.id,row_number() OVER (ORDER BY e.t DESC,e.uid DESC,r.uid DESC),
                    e.event_key,r.uid
                FROM made,radio.event e JOIN radio.recording r ON r.id=e.recording_id
                WHERE {where} RETURNING selection)
            SELECT made.id,(SELECT count(*) FROM found) FROM made""",
            params or {},
        )
    ).fetchone()
    assert row
    await conn.execute("UPDATE viewer.selection SET items=%s WHERE id=%s", (row[1], row[0]))
    return row


async def _enqueue(
    conn: AsyncConnection, seq: int, kind: str, spec: dict[str, Any], total: int
) -> UUID:
    job = await jobs.add(conn, kind, spec | {"set": seq}, total)
    await conn.execute("UPDATE viewer.change_set SET job=%s WHERE seq=%s", (job, seq))
    return job


async def start(conn: AsyncConnection, edit: store.Edit, selection: UUID) -> tuple[UUID, UUID]:
    """Change every item of a frozen list. Return the change and its job."""
    if not store.KINDS[edit.kind].on_item:
        raise Problem("bad_kind", "This kind of change is not made on items.")
    row = await (
        await conn.execute("SELECT items FROM viewer.selection WHERE id=%s", (selection,))
    ).fetchone()
    if not row:
        raise Problem("no_selection", "There is no such list of items.", 404)
    await store.lock(conn)
    seq, public = await store.new_set(conn, store.describe(edit), edit.source, selection)
    return public, await _enqueue(conn, seq, "edit", {}, row[0])


async def retry(conn: AsyncConnection, public: UUID) -> UUID:
    """Try again the items that a bulk edit could not reach, and only those."""
    await store.lock(conn)
    row = await (
        await conn.execute(
            """SELECT s.seq,(SELECT count(*) FROM viewer.failure WHERE change_set=s.seq),
                (SELECT state FROM viewer.job WHERE id=s.job) FROM viewer.change_set s WHERE s.id=%s""",
            (public,),
        )
    ).fetchone()
    if not row:
        raise Problem("no_change", "There is no such change.", 404)
    if row[2] in ("waiting", "running"):
        raise Problem("still_running", "This change is still being made.", 409, retry=True)
    if not row[1]:
        raise Problem("nothing_to_do", "No item is left to try again.", 409)
    return await _enqueue(conn, row[0], "edit", {"failures": True}, row[1])


async def turn(conn: AsyncConnection, public: UUID, action: store.Action) -> UUID | None:
    """Undo or redo now, or return the job that will do it."""
    seq, attempt, count = await store.begin(conn, public, action)
    if count > store.BATCH:
        return await _enqueue(conn, seq, "turn", {"action": action, "attempt": attempt}, count)
    await store.turn(conn, seq, action, attempt)
    return None


@jobs.handler("edit")
async def _edit(conn: AsyncConnection, job: jobs.Job) -> bool:
    seq = job.spec["set"]
    await store.lock(conn)
    row = await (
        await conn.execute(
            "SELECT edit,source,selection FROM viewer.change_set WHERE seq=%s", (seq,)
        )
    ).fetchone()
    assert row
    edit = store.Edit(row[0]["kind"], row[0]["value"], row[0]["subject"], row[1])
    if job.spec.get("failures"):
        query, owner = "viewer.failure WHERE change_set=%s", seq
    else:
        query, owner = "viewer.selection_item WHERE selection=%s", row[2]
    rows = await (
        await conn.execute(
            f"SELECT place,key,recording FROM {query} AND place>%s ORDER BY place LIMIT %s",
            (owner, job.place, store.BATCH),
        )
    ).fetchall()
    if not rows:
        return True
    known = await items.ensure(conn, [(key, uid) for _, key, uid in rows])
    await store.put(conn, seq, edit, [known[k, r] for _, k, r in rows if (k, r) in known])
    await conn.execute(
        "DELETE FROM viewer.failure WHERE change_set=%s AND place=ANY(%s)",
        (seq, [place for place, _, _ in rows]),
    )
    async with conn.cursor() as cursor:
        await cursor.executemany(
            "INSERT INTO viewer.failure(change_set,place,key,recording,problem) VALUES(%s,%s,%s,%s,%s)",
            [(seq, place, k, r, _GONE) for place, k, r in rows if (k, r) not in known],
        )
    job.progress += len(rows)
    job.place = rows[-1][0]
    return len(rows) < store.BATCH


@jobs.handler("turn")
async def _turn(conn: AsyncConnection, job: jobs.Job) -> bool:
    await store.lock(conn)
    spec = job.spec
    count, job.place = await store.turn(
        conn, spec["set"], spec["action"], spec["attempt"], job.place
    )
    job.progress += count
    return count < store.BATCH
