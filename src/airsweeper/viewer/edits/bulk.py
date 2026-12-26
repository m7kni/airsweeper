"""Change a frozen list of items, or undo a large change, as a background job."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, LiteralString
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from airsweeper.viewer import jobs
from airsweeper.viewer.edits import items, store
from airsweeper.viewer.errors import Problem

_GONE = "This item is not in the search copy now."
_LATER = "It was changed later."
_SLOT = "jsonb_build_array(d.kind,d.subject,d.source)::text"
_ASKED = "jsonb_build_array(%(kind)s::text,%(subject)s::text,%(source)s::text)::text"


async def freeze(
    conn: AsyncConnection, where: LiteralString, params: Mapping[str, Any] | None = None
) -> tuple[UUID, int]:
    """Write down which items match now. "where" is SQL as for paging.page().

    One statement reads them all, so an item that is loaded meanwhile is either in or out for good.
    It also keeps the edits that each item has now. A later bulk edit replaces only those.
    """
    row = await (
        await conn.execute(
            f"""WITH made AS (INSERT INTO viewer.selection(items) VALUES(0) RETURNING id),
            found AS (INSERT INTO viewer.selection_item(selection,place,key,recording,seen)
                SELECT made.id,row_number() OVER (ORDER BY e.t DESC,e.uid DESC,r.uid DESC),
                    e.event_key,r.uid,(SELECT jsonb_object_agg({_SLOT},d.value)
                        FROM viewer.item i JOIN viewer.edit d ON d.item=i.id
                        WHERE i.key=e.event_key AND i.recording=r.uid)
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


async def start(
    conn: AsyncConnection, edit: store.Edit, selection: UUID, was: Mapping[str, Any] | None = None
) -> tuple[UUID, UUID, int]:
    """Change every item of a frozen list. Return the change, its job and what it will replace.

    A note or correction that is not the one in the list any more is left alone and reported.
    {"was": value} names the one value to replace instead.
    """
    if not store.KINDS[edit.kind].on_item:
        raise Problem("bad_kind", "This kind of change is not made on items.")
    row = await (
        await conn.execute("SELECT items FROM viewer.selection WHERE id=%s", (selection,))
    ).fetchone()
    if not row:
        raise Problem("no_selection", "There is no such list of items.", 404)
    await store.lock(conn)
    about = store.describe(edit) | dict(was or {})
    seq, public = await store.new_set(conn, about, edit.source, selection)
    replaces = await (
        await conn.execute(
            f"""SELECT count(*) FROM viewer.selection_item WHERE selection=%(selection)s
            AND seen->{_ASKED}<>coalesce(%(value)s::jsonb,'null')
            AND (NOT %(given)s OR seen->{_ASKED}=%(was)s::jsonb)""",
            _values(edit, about) | {"selection": selection},
        )
    ).fetchone()
    assert replaces
    return public, await _enqueue(conn, seq, "edit", {}, row[0]), replaces[0]


def _values(edit: store.Edit, about: Mapping[str, Any]) -> dict[str, Any]:
    was = about.get("was")
    return {
        "kind": edit.kind,
        "subject": edit.subject,
        "source": edit.source,
        "value": None if edit.value is None else Jsonb(edit.value),
        "given": "was" in about,
        "was": None if was is None else Jsonb(was),
    }


async def _changed_later(
    conn: AsyncConnection,
    edit: store.Edit,
    about: Mapping[str, Any],
    selection: UUID,
    found: Mapping[int, int],
) -> set[int]:
    """The places whose value is neither the expected nor the new one. Needs the lock."""
    if not store.KINDS[edit.kind].guarded:
        return set()
    rows = await conn.execute(
        f"""SELECT s.place FROM unnest(%(places)s::bigint[],%(items)s::bigint[]) f(place,item)
        JOIN viewer.selection_item s ON s.selection=%(selection)s AND s.place=f.place
        LEFT JOIN viewer.edit e ON e.kind=%(kind)s AND e.subject=%(subject)s
            AND e.source=%(source)s AND coalesce(e.item,0)=f.item
        WHERE e.value IS DISTINCT FROM %(value)s::jsonb AND e.value IS DISTINCT FROM
                CASE WHEN %(given)s THEN %(was)s::jsonb ELSE s.seen->{_ASKED} END""",
        _values(edit, about)
        | {"selection": selection, "places": list(found), "items": list(found.values())},
    )
    return {place async for (place,) in rows}


async def retry(conn: AsyncConnection, public: UUID) -> UUID:
    """Try again the items that a bulk edit had to leave, and only those."""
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
    await _turn_batch(conn, seq, action, attempt)
    return None


async def _turn_batch(
    conn: AsyncConnection, seq: int, action: store.Action, attempt: int, after: int = 0
) -> tuple[int, int]:
    """store.turn(), on items whose place in the search copy is known to be right."""
    row = await (
        await conn.execute(
            """SELECT array_agg(DISTINCT item) FILTER (WHERE item IS NOT NULL),bool_or(kind='link')
            FROM (SELECT item,kind FROM viewer.change WHERE change_set=%s AND result=%s AND id>%s
                ORDER BY id LIMIT %s) c""",
            (seq, "done" if action == "undo" else "undone", after, store.BATCH),
        )
    ).fetchone()
    assert row
    numbers, links = row[0] or [], row[1]
    await items.reconcile(conn, numbers)
    turned = await store.turn(conn, seq, action, attempt, after)
    if links:  # these items now have another key
        await items.reconcile(conn, numbers)
    return turned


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
    rows = await (
        await conn.execute(
            """SELECT s.place,s.key,s.recording FROM viewer.selection_item s
            WHERE s.selection=%s AND s.place>%s AND (NOT %s OR EXISTS(SELECT FROM viewer.failure f
                WHERE f.change_set=%s AND f.place=s.place)) ORDER BY s.place LIMIT %s""",
            (row[2], job.place, job.spec.get("failures", False), seq, store.BATCH),
        )
    ).fetchall()
    if not rows:
        return True
    known = await items.locate(conn, [(key, uid) for _, key, uid in rows])
    row_of = {place: known[k, r][0] for place, k, r in rows if (k, r) in known}
    found = {place: row_of[place] for place, k, r in rows if (k, r) in known and known[k, r][1]}
    later = await _changed_later(conn, edit, row[0], row[2], found)
    free = [number for place, number in found.items() if place not in later]
    await store.put(conn, seq, edit, list(dict.fromkeys(free)))
    await conn.execute(
        "DELETE FROM viewer.failure WHERE change_set=%s AND place=ANY(%s)",
        (seq, [place for place, _, _ in rows]),
    )
    async with conn.cursor() as cursor:
        await cursor.executemany(
            """INSERT INTO viewer.failure(change_set,place,key,recording,item,problem)
            VALUES(%s,%s,%s,%s,%s,%s)""",
            [
                (seq, place, k, r, row_of.get(place), _LATER if place in later else _GONE)
                for place, k, r in rows
                if place in later or place not in found
            ],
        )
    job.progress += len(rows)
    job.place = rows[-1][0]
    return len(rows) < store.BATCH


@jobs.handler("turn")
async def _turn(conn: AsyncConnection, job: jobs.Job) -> bool:
    await store.lock(conn)
    spec = job.spec
    count, job.place = await _turn_batch(
        conn, spec["set"], spec["action"], spec["attempt"], job.place
    )
    job.progress += count
    return count < store.BATCH
