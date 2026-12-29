"""Which decoded item an edit belongs to, also after a better decoder has moved it.

locate() finds the row of an item under any key that it has had, and reconcile() follows items that
have moved. They only help a write to reach the right item. Whether it may be written is checked by
store.py in the write itself, so a caller that forgets this module changes nothing by mistake.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from typing import Any, LiteralString
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from airsweeper.viewer import ids, jobs
from airsweeper.viewer.db import Database
from airsweeper.viewer.edits import store
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.paging import stamp

BATCH = 500
# An item may move this far and still be the same one. It is "alone" when nothing like it is
# within twice that, so two moved items can never both claim the one that is left.
NEAR = "interval '0.25 seconds'"
# On frames, look up the frequency and time before filtering by recording.
# Otherwise PostgreSQL can build a bitmap of the entire recording per edit.
# For crowded windows fall back to the full predicate: the limit only chooses
# the cheaper plan, never which neighbours count.
_WINDOW = f"""o.freq_hz=e.freq_hz AND o.t BETWEEN e.t-2*{NEAR} AND e.t+2*{NEAR}"""
_OTHER = """o.recording_id=e.recording_id AND o.protocol_id IS NOT DISTINCT FROM e.protocol_id
    AND o.id<>e.id"""
_ALONE = f"""CASE WHEN e.kind='frame' THEN (
        SELECT CASE WHEN count(*)=32 THEN NOT EXISTS(
            SELECT FROM radio.event o WHERE o.kind='frame' AND {_WINDOW} AND {_OTHER})
        ELSE NOT coalesce(bool_or({_OTHER}),false) END
        FROM (SELECT id,recording_id,protocol_id FROM radio.event o
            WHERE o.kind='frame' AND {_WINDOW} LIMIT 32) o)
    ELSE NOT EXISTS(SELECT FROM radio.event o WHERE o.kind<>'frame' AND o.kind=e.kind
        AND {_WINDOW} AND {_OTHER}) END"""


_WANTED = "unnest(%(keys)s::text[],%(recordings)s::uuid[]) w(key,recording)"


DEFERRED: LiteralString = "ARRAY(SELECT jsonb_build_array(key,recording) FROM anchors WHERE moved)"


def remembering(targets: LiteralString) -> LiteralString:
    """Anchor new event IDs under the edit lock. Return possible moves via DEFERRED."""
    # A new anchor would take the destination away from a moved item. Defer
    # just the matches with a nearby, now absent anchor (using item_near),
    # rather than moving the whole set of receipts through Python.
    return f"""anchors AS MATERIALIZED (
        SELECT e.event_key AS key,r.uid AS recording,e.kind::text AS kind,p.name AS protocol,
            e.freq_hz,e.t,e.sample_start AS sample,e.id AS event,{_ALONE} AS alone,
            EXISTS(SELECT FROM viewer.item i
                WHERE i.recording=r.uid AND i.freq_hz=e.freq_hz AND i.kind=e.kind::text
                AND i.protocol IS NOT DISTINCT FROM p.name AND i.state='linked' AND i.alone
                AND i.t BETWEEN e.t-{NEAR} AND e.t+{NEAR}
                AND NOT EXISTS(SELECT FROM radio.event old WHERE old.recording_id=r.id
                    AND old.uid=left(i.key,32)::uuid AND old.event_key=i.key)) AS moved
        FROM ({targets}) w CROSS JOIN LATERAL (SELECT * FROM radio.event WHERE id=w.id OFFSET 0) e
        JOIN radio.recording r ON r.id=e.recording_id LEFT JOIN radio.protocol p ON p.id=e.protocol_id
        WHERE NOT EXISTS(SELECT FROM viewer.item i WHERE i.key=e.event_key AND i.recording=r.uid)),
    tracked AS (INSERT INTO viewer.item(key,recording,kind,protocol,freq_hz,t,sample,event,alone)
        SELECT key,recording,kind,protocol,freq_hz,t,sample,event,alone FROM anchors WHERE NOT moved
        ON CONFLICT(key,recording) DO NOTHING)"""


async def finish_remembering(conn: AsyncConnection, deferred: list[list[str]]) -> None:
    """Reconcile and anchor only the references the bulk insert could not safely remember."""
    if deferred:
        await locate(conn, [(key, UUID(recording)) for key, recording in deferred])


def _pairs(wanted: Sequence[tuple[str, UUID]]) -> dict[str, Any]:
    return {"keys": [key for key, _ in wanted], "recordings": [uid for _, uid in wanted]}


async def _refresh(conn: AsyncConnection, wanted: Sequence[tuple[str, UUID]]) -> None:
    """Reconcile the items that these keys lead to, and those that may have moved to them."""
    rows = await conn.execute(
        f"""SELECT k.item FROM {_WANTED} JOIN viewer.known_key k
            ON k.key=w.key AND k.recording=w.recording
        UNION SELECT i.id FROM {_WANTED} JOIN radio.recording r ON r.uid=w.recording
        JOIN {store.KEYED_EVENT.format(w="w")}
        JOIN viewer.item i ON i.recording=w.recording AND i.freq_hz=e.freq_hz
            AND i.t BETWEEN e.t-{NEAR} AND e.t+{NEAR}""",
        _pairs(wanted),
    )
    await reconcile(conn, [number async for (number,) in rows])


async def locate(
    conn: AsyncConnection, wanted: Sequence[tuple[str, UUID]]
) -> dict[tuple[str, UUID], int]:
    """Find the row in viewer.item for each (key, recording).

    An old key leads to the item's present place. An item without a row gets one if it is in the
    search copy, and is left out if not.
    """
    await store.lock(conn)
    if await store.copy_there(conn):
        await _refresh(conn, wanted)
        await conn.execute(
            f"""INSERT INTO viewer.item(key,recording,kind,protocol,freq_hz,t,sample,event,alone)
            SELECT e.event_key,r.uid,e.kind::text,p.name,e.freq_hz,e.t,e.sample_start,e.id,{_ALONE}
            FROM {_WANTED} JOIN radio.recording r ON r.uid=w.recording
            JOIN {store.KEYED_EVENT.format(w="w")}
            LEFT JOIN radio.protocol p ON p.id=e.protocol_id
            ON CONFLICT(key,recording) DO NOTHING""",
            _pairs(wanted),
        )
    rows = await conn.execute(
        f"""SELECT DISTINCT ON (w.key,w.recording) w.key,w.recording,k.item
        FROM {_WANTED} JOIN viewer.known_key k ON k.key=w.key AND k.recording=w.recording
        ORDER BY w.key,w.recording,k.link IS NOT NULL,k.link DESC""",
        _pairs(wanted),
    )
    return {(key, uid): number async for key, uid, number in rows}


async def named(conn: AsyncConnection, key: str, within: str = "") -> tuple[str, UUID]:
    """The one item that a browser means, from the search copy or from an earlier edit."""
    ids.item(key)
    found: dict[str, Any] = {"items": [], "several": False}
    if await store.copy_there(conn):
        found = await ids.find(conn, key, within)
    if found["several"]:
        raise Problem("several", "This key is in two recordings. Say which one.", 409)
    if found["items"]:
        return found["items"][0]["key"], ids.recording(found["items"][0]["recording"])
    rows = await (
        await conn.execute(
            """SELECT DISTINCT key,recording FROM viewer.known_key WHERE left(key,length(%(key)s))=%(key)s
            AND (%(within)s::uuid IS NULL OR recording=%(within)s) LIMIT 2""",
            {"key": key, "within": ids.recording(within) if within else None},
        )
    ).fetchall()
    if len(rows) != 1:
        raise Problem("no_item", "There is no such item.", 404)
    return rows[0]


def _place(row: dict[str, Any]) -> dict[str, Any]:
    """An item as the history keeps it."""
    return {
        "key": row["key"],
        "recording": row["recording"].hex,
        "kind": row["kind"],
        "protocol": row["protocol"],
        "freq_hz": row["freq_hz"],
        "t": stamp(row["t"]),
        "sample": row["sample"],
    }


async def _link(conn: AsyncConnection, links: list[tuple[int, dict, dict]], source: str) -> int:
    moved = await store.link(conn, links, source)
    # Note where the items are now, so that the next load can move them again.
    await conn.execute(
        f"""UPDATE viewer.item i SET event=e.id,alone={_ALONE}
        FROM viewer.item moved JOIN radio.recording r ON r.uid=moved.recording
        JOIN {store.KEYED_EVENT.format(w="moved")}
        WHERE i.id=moved.id AND moved.event=0"""
    )
    return moved


async def reconcile(conn: AsyncConnection, numbers: Sequence[int]) -> None:
    """Check these items against the search copy now. Needs the lock.

    An item that is there is linked. One that moved is followed if there is one clear match, and
    any other goes on the "Needs a look" list. An item whose recording is not loaded is left as it
    is: a rebuild may still be running.

    A match must not have been there beside the item at the last check, so every check stores
    whether the item is alone. If a neighbour came and the item went since then, the rows are the
    same as after a move, and it counts as one. The history shows it, and it can be undone.
    """
    if not numbers or not await store.copy_there(conn):
        return
    async with conn.cursor(row_factory=dict_row) as cursor:
        # One statement, so that a load cannot commit between looking for the item and its like.
        await cursor.execute(
            f"""SELECT i.*,r.id AS loaded,e.id AS found,e.t AS now,
                e.id IS NOT NULL AND {_ALONE} AS lonely,
                near.number,near.key AS near_key,near.t AS near_t,near.sample AS near_sample,
                near.taken
            FROM viewer.item i
            LEFT JOIN radio.recording r ON r.uid=i.recording
            LEFT JOIN {store.KEYED_EVENT.format(w="i")}
            LEFT JOIN LATERAL (
                SELECT count(*) AS number,min(o.event_key) AS key,min(o.t) AS t,
                    min(o.sample_start) AS sample,bool_or(EXISTS(SELECT FROM viewer.item x
                        WHERE x.key=o.event_key AND x.recording=i.recording)) AS taken
                FROM radio.event o LEFT JOIN radio.protocol p ON p.id=o.protocol_id
                WHERE e.id IS NULL AND i.state='linked' AND o.recording_id=r.id
                    AND o.freq_hz=i.freq_hz AND o.kind::text=i.kind
                    AND p.name IS NOT DISTINCT FROM i.protocol
                    AND o.t BETWEEN i.t-{NEAR} AND i.t+{NEAR}) near ON true
            WHERE i.id=ANY(%s) ORDER BY i.id""",
            (list(numbers),),
        )
        rows = await cursor.fetchall()
    seen, links, doubtful = [], [], []
    claims = Counter((row["near_key"], row["recording"]) for row in rows if row["near_key"])
    for row in rows:
        if row["found"]:
            # A neighbour can come or go while the item keeps its row, and a corrected start of the
            # recording changes the time but not the key. A later match trusts what is stored here.
            now = (row["found"], row["lonely"], row["now"])
            if row["state"] != "linked" or now != (row["event"], row["alone"], row["t"]):
                seen.append((*now, row["id"]))
        elif row["loaded"] and row["state"] == "linked":
            if not row["number"]:
                reason = "Nothing like it is there now."
            elif row["number"] > 1:
                reason = "More than one item could be it."
            elif not row["alone"] or claims[row["near_key"], row["recording"]] > 1:
                reason = "There were similar items close by."
            elif row["taken"]:
                reason = "The item that is there now has edits or history of its own."
            else:
                old = _place(row)
                new = old | {
                    "key": row["near_key"],
                    "t": stamp(row["near_t"]),
                    "sample": row["near_sample"],
                }
                links.append((row["id"], old, new))
                continue
            doubtful.append((reason, row["id"]))
    async with conn.cursor() as cursor:
        if seen:
            await cursor.executemany(
                """UPDATE viewer.item SET state='linked',reason=NULL,event=%s,alone=%s,t=%s
                WHERE id=%s""",
                seen,
            )
        if doubtful:
            await cursor.executemany(
                "UPDATE viewer.item SET state='look',reason=%s WHERE id=%s", doubtful
            )
    if links:
        await _link(conn, links, "worker")


async def relink(conn: AsyncConnection, after: int = 0) -> int | None:
    """Reconcile one batch of all items. Return where to go on.

    Items without a present edit count too: undo or redo can bring one back.
    """
    await store.lock(conn)
    rows = await conn.execute(
        "SELECT id FROM viewer.item WHERE id>%s ORDER BY id LIMIT %s", (after, BATCH)
    )
    numbers = [number async for (number,) in rows]
    await reconcile(conn, numbers)
    return numbers[-1] if len(numbers) == BATCH else None


_checked: dict[str, tuple] = {}


@jobs.every(60)
async def after_a_load(db: Database) -> None:
    """Look for moved items when the search copy has new rows or was rebuilt, and once an hour."""
    async with db.edit() as conn:
        if not await store.copy_there(conn):
            return
        # A rebuild can reuse the last number. A view has an OID but no file.
        # Include the server start time and check hourly for deletions too.
        marker = await (
            await conn.execute(
                """SELECT max(id),'radio.event'::regclass::oid,pg_relation_filenode('radio.event'),
                    pg_postmaster_start_time(),
                    date_trunc('hour',now())
                FROM radio.event"""
            )
        ).fetchone()
    assert marker
    if _checked.get("marker") == marker:
        return
    place: int | None = 0
    while place is not None:
        async with db.edit(60) as conn:
            place = await relink(conn, place)
    _checked["marker"] = marker


async def look(conn: AsyncConnection) -> list[dict[str, Any]]:
    """The "Needs a look" list: items that are not certain any more, with their edits."""
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(
            """SELECT i.*,jsonb_agg(jsonb_build_object('kind',e.kind,'subject',e.subject,
                'source',e.source,'value',e.value) ORDER BY e.kind,e.subject,e.source) AS edits
            FROM viewer.item i JOIN viewer.edit e ON e.item=i.id
            WHERE i.state='look' GROUP BY i.id ORDER BY i.t DESC,i.id"""
        )
        return [
            _place(row) | {"reason": row["reason"], "edits": row["edits"]}
            for row in await cursor.fetchall()
        ]


async def _looked(conn: AsyncConnection, key: str, recording: UUID) -> dict[str, Any]:
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(
            f"SELECT * FROM viewer.item i WHERE key=%s AND recording=%s AND {store.LISTED}",
            (key, recording),
        )
        if row := await cursor.fetchone():
            return row
    raise Problem("no_item", "This item is not on the list.", 404)


async def keep(conn: AsyncConnection, key: str, recording: UUID) -> None:
    """Take an item off the list and leave its edits on the old key."""
    await locate(conn, [(key, recording)])  # it may be back
    row = await _looked(conn, key, recording)
    await conn.execute("UPDATE viewer.item SET state='kept',reason=NULL WHERE id=%s", (row["id"],))


async def remove(
    conn: AsyncConnection,
    key: str,
    recording: UUID,
    kind: str,
    subject: str = "",
    source: str = "hand",
    was: Any = None,
) -> UUID:
    """Remove one edit from an item on the list. "was" is the value that the list showed."""
    await locate(conn, [(key, recording)])  # it may be back
    row = await _looked(conn, key, recording)
    edit = store.Edit(kind, None, subject, source)
    return await store.save(conn, edit, [row["id"]], was, listed=True)


async def undo(conn: AsyncConnection, key: str, recording: UUID, change: UUID) -> dict[str, Any]:
    """Undo a change on one item on the list, and only there."""
    await locate(conn, [(key, recording)])  # it may be back
    row = await _looked(conn, key, recording)
    seq, attempt, _ = await store.begin(conn, change, "undo", row["id"])
    await store.turn(conn, seq, "undo", attempt, listed=row["id"])
    return await store.details(conn, change, held=True)


async def link(conn: AsyncConnection, key: str, recording: UUID, to: str, within: str = "") -> None:
    """Move the edits of an item on the list to the item that the owner chose."""
    await store.lock(conn)
    chosen = await named(conn, to, within)
    if not await store.copy_there(conn):
        raise Problem("no_item", "The search copy is not there now.", 503, retry=True)
    await _refresh(conn, [(key, recording), chosen])
    old = await _looked(conn, key, recording)
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(
            """SELECT e.event_key AS key,r.uid AS recording,e.kind::text AS kind,p.name AS protocol,
                e.freq_hz,e.t,e.sample_start AS sample,EXISTS(SELECT FROM viewer.item x
                    WHERE x.key=e.event_key AND x.recording=r.uid) AS taken
            FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
            LEFT JOIN radio.protocol p ON p.id=e.protocol_id
            WHERE e.uid=left(%(key)s,32)::uuid AND e.event_key=%(key)s AND r.uid=%(recording)s""",
            {"key": chosen[0], "recording": chosen[1]},
        )
        new = await cursor.fetchone()
    if not new:
        raise Problem("no_item", "That item is not in the search copy now.", 404)
    if new["taken"]:
        raise Problem("has_edits", "That item has edits or history of its own.", 409)
    if not await _link(conn, [(old["id"], _place(old), _place(new))], "hand"):
        raise Problem("no_item", "That item is not in the search copy now.", 404, retry=True)
