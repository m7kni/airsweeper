"""Which decoded item an edit belongs to, also after a better decoder has moved it."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from airsweeper.viewer import ids, jobs
from airsweeper.viewer.db import Database
from airsweeper.viewer.edits import store
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.paging import stamp

BATCH = 500
# An item may move this far and still be the same one. It is "alone" when nothing like it is
# within twice that, so two moved items can never both claim the one that is left.
NEAR = "interval '0.25 seconds'"
_LIKE = """o.recording_id={e}.recording_id AND o.freq_hz={e}.freq_hz AND o.kind={e}.kind
    AND o.protocol_id IS NOT DISTINCT FROM {e}.protocol_id"""
_ALONE = f"""NOT EXISTS(SELECT FROM radio.event o WHERE {_LIKE.format(e="e")} AND o.id<>e.id
    AND o.t BETWEEN e.t-2*{NEAR} AND e.t+2*{NEAR})"""
_SAME = "e.uid=left({w}.key,32)::uuid AND e.event_key={w}.key"


async def ensure(
    conn: AsyncConnection, wanted: Sequence[tuple[str, UUID]]
) -> dict[tuple[str, UUID], int]:
    """Give each (key, recording) its row in viewer.item. Leaves out those that exist nowhere."""
    values = {"keys": [key for key, _ in wanted], "recordings": [uid for _, uid in wanted]}
    await conn.execute(
        f"""INSERT INTO viewer.item(key,recording,kind,protocol,freq_hz,t,sample,event,alone)
        SELECT e.event_key,r.uid,e.kind::text,p.name,e.freq_hz,e.t,e.sample_start,e.id,{_ALONE}
        FROM unnest(%(keys)s::text[],%(recordings)s::uuid[]) w(key,recording)
        JOIN radio.recording r ON r.uid=w.recording
        JOIN radio.event e ON e.recording_id=r.id AND {_SAME.format(w="w")}
        LEFT JOIN radio.protocol p ON p.id=e.protocol_id
        ON CONFLICT(key,recording) DO NOTHING""",
        values,
    )
    rows = await conn.execute(
        """SELECT i.key,i.recording,i.id FROM unnest(%(keys)s::text[],%(recordings)s::uuid[]) w(key,recording)
        JOIN viewer.item i ON (i.key,i.recording)=(w.key,w.recording)""",
        values,
    )
    return {(key, uid): number async for key, uid, number in rows}


async def named(conn: AsyncConnection, key: str, within: str = "") -> tuple[str, UUID]:
    """The one item that a browser means, from the search copy or from an earlier edit."""
    found = await ids.find(conn, key, within)
    if found["several"]:
        raise Problem("several", "This key is in two recordings. Say which one.", 409)
    if found["items"]:
        return found["items"][0]["key"], ids.recording(found["items"][0]["recording"])
    rows = await (
        await conn.execute(
            """SELECT key,recording FROM viewer.item WHERE left(key,length(%(key)s))=%(key)s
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


async def _link(conn: AsyncConnection, links: list[tuple[int, dict, dict]], source: str) -> None:
    seq, _ = await store.new_set(conn, {"kind": "link"}, source)
    async with conn.cursor() as cursor:
        await cursor.executemany(
            """INSERT INTO viewer.change(change_set,kind,subject,source,item,before,after,result)
            VALUES(%s,'link','',%s,%s,%s,%s,'done')""",
            [(seq, source, item, Jsonb(old), Jsonb(new)) for item, old, new in links],
        )
    await store.move(conn, seq, None, "after")
    # Note where the items are now, so that the next load can move them again.
    await conn.execute(
        f"""UPDATE viewer.item i SET event=e.id,alone={_ALONE}
        FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
        WHERE i.event=0 AND r.uid=i.recording AND {_SAME.format(w="i")}"""
    )


async def relink(conn: AsyncConnection, after: int = 0) -> int | None:
    """Check one batch of edited items against the search copy. Return where to go on.

    An item whose recording is not loaded is left as it is: a rebuild may still be running.
    """
    await store.lock(conn)
    async with conn.cursor(row_factory=dict_row) as cursor:
        # One statement, so that a load cannot commit between looking for the item and its like.
        await cursor.execute(
            f"""SELECT i.*,r.id AS loaded,e.id AS found,e.id IS NOT NULL AND {_ALONE} AS lonely,
                near.number,near.key AS near_key,near.t AS near_t,near.sample AS near_sample,
                near.taken
            FROM (SELECT * FROM viewer.item w WHERE w.id>%(after)s
                AND EXISTS(SELECT FROM viewer.edit WHERE item=w.id) ORDER BY w.id LIMIT %(batch)s) i
            LEFT JOIN radio.recording r ON r.uid=i.recording
            LEFT JOIN radio.event e ON e.recording_id=r.id AND {_SAME.format(w="i")}
            LEFT JOIN LATERAL (
                SELECT count(*) AS number,min(o.event_key) AS key,min(o.t) AS t,
                    min(o.sample_start) AS sample,bool_or(EXISTS(SELECT FROM viewer.item x
                        WHERE x.key=o.event_key AND x.recording=i.recording)) AS taken
                FROM radio.event o LEFT JOIN radio.protocol p ON p.id=o.protocol_id
                WHERE e.id IS NULL AND i.state='linked' AND o.recording_id=r.id
                    AND o.freq_hz=i.freq_hz AND o.kind::text=i.kind
                    AND p.name IS NOT DISTINCT FROM i.protocol
                    AND o.t BETWEEN i.t-{NEAR} AND i.t+{NEAR}) near ON true
            ORDER BY i.id""",
            {"after": after, "batch": BATCH},
        )
        rows = await cursor.fetchall()
    seen, links, doubtful = [], [], []
    for row in rows:
        if row["found"]:
            if row["state"] != "linked" or row["found"] != row["event"]:
                seen.append((row["found"], row["lonely"], row["id"]))
        elif row["loaded"] and row["state"] == "linked":
            if not row["number"]:
                reason = "Nothing like it is there now."
            elif row["number"] > 1:
                reason = "More than one item could be it."
            elif not row["alone"]:
                reason = "There were similar items close by."
            elif row["taken"]:
                reason = "The item that is there now has edits of its own."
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
                "UPDATE viewer.item SET state='linked',reason=NULL,event=%s,alone=%s WHERE id=%s",
                seen,
            )
        if doubtful:
            await cursor.executemany(
                "UPDATE viewer.item SET state='look',reason=%s WHERE id=%s", doubtful
            )
    if links:
        await _link(conn, links, "worker")
    return rows[-1]["id"] if len(rows) == BATCH else None


_checked: dict[str, tuple] = {}


@jobs.every(60)
async def after_a_load(db: Database) -> None:
    """Look for moved items when the search copy has new rows or was rebuilt, and once after a start."""
    async with db.edit() as conn:
        # A rebuilt copy can end at the same number, but its table is then another file. A new
        # database server could repeat both, but not its start time.
        marker = await (
            await conn.execute(
                """SELECT max(id),pg_relation_filenode('radio.event'),pg_postmaster_start_time()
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
    """The "Needs a look" list: edits whose item is not certain any more."""
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(
            """SELECT i.*,array_agg(DISTINCT e.kind ORDER BY e.kind) AS edits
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
            "SELECT * FROM viewer.item WHERE key=%s AND recording=%s AND state='look'",
            (key, recording),
        )
        if row := await cursor.fetchone():
            return row
    raise Problem("no_item", "This item is not on the list.", 404)


async def keep(conn: AsyncConnection, key: str, recording: UUID) -> None:
    """Take an item off the list and leave its edits on the old key."""
    await store.lock(conn)
    row = await _looked(conn, key, recording)
    await conn.execute("UPDATE viewer.item SET state='kept',reason=NULL WHERE id=%s", (row["id"],))


async def link(conn: AsyncConnection, key: str, recording: UUID, to: str, within: str = "") -> None:
    """Move the edits of an item on the list to the item that the owner chose."""
    await store.lock(conn)
    old = await _looked(conn, key, recording)
    chosen = await named(conn, to, within)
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
    if not new or new["taken"]:
        raise Problem("has_edits", "That item has edits of its own.", 409)
    await _link(conn, [(old["id"], _place(old), _place(new))], "hand")
