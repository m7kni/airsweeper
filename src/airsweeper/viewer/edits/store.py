"""Make, undo and redo changes, and read their history.

A slot is a kind, a subject, a source and an item. A change that gave its slot a new value is "in
force" until it is undone. It can be undone only while no later change to the slot is in force, and
redone only on the value it started from. The same tag from the owner and from a rule are two slots.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from airsweeper.viewer.errors import Problem
from airsweeper.viewer.ids import Identity
from airsweeper.viewer.paging import stamp

_LOCK = 319000402
BATCH = 500


async def lock(conn: AsyncConnection) -> None:
    """Hold off every other edit until this transaction ends."""
    await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK,))


def _flag(value: Any) -> Any:
    if value is not True:
        raise Problem("bad_value", "This can only be on or off.")
    return value


def _text(value: Any) -> Any:
    if not isinstance(value, str) or "\0" in value:
        raise Problem("bad_value", "This must be text.")
    return value.strip() or None


def _needed(subject: str) -> str:
    if not subject:
        raise Problem("bad_subject", "Say which tag or field to change.")
    return subject


def _nothing(subject: str) -> str:
    if subject:
        raise Problem("bad_subject", "This kind of change has no subject.")
    return subject


@dataclass(frozen=True, slots=True)
class Kind:
    on_item: bool
    guarded: bool  # refuse to replace a value that the writer has not seen
    subject: Callable[[str], str]
    value: Callable[[Any], Any]  # returns None to remove the value


# A later part of the viewer adds its own kind here, from its own module. It needs no new table.
KINDS = {
    "tag": Kind(True, False, _needed, _flag),
    "favourite": Kind(True, False, _nothing, _flag),
    "note": Kind(True, True, _nothing, _text),
    "correction": Kind(True, True, _needed, lambda value: value),
    "name": Kind(False, True, lambda subject: str(Identity.parse(subject)), _text),
}


@dataclass(frozen=True, slots=True)
class Edit:
    kind: str
    value: Any  # None removes it
    subject: str = ""
    source: str = "hand"

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise Problem("bad_kind", "There is no such kind of change.")
        kind = KINDS[self.kind]
        object.__setattr__(self, "subject", kind.subject(self.subject))
        if self.value is not None:
            object.__setattr__(self, "value", kind.value(self.value))


class Outdated(Problem):
    """Somebody else saved first. The reply holds both versions, so that nothing is lost."""

    def __init__(self, yours: Any, current: Any) -> None:
        super().__init__("changed_meanwhile", "This was changed in another window.", 409)
        self.body["error"] |= {"yours": yours, "current": current}


async def tag(conn: AsyncConnection, name: Any) -> str:
    """The id of the tag with this name, made when needed. Capitals make no difference."""
    text = _text(name)
    if not text:
        raise Problem("bad_subject", "A tag needs a name.")
    await conn.execute(
        "INSERT INTO viewer.tag(name) VALUES(%s) ON CONFLICT(lower(name)) DO NOTHING", (text,)
    )
    row = await (
        await conn.execute("SELECT id FROM viewer.tag WHERE lower(name)=lower(%s)", (text,))
    ).fetchone()
    assert row
    return str(row[0])


async def new_set(
    conn: AsyncConnection, edit: dict[str, Any], source: str, selection: UUID | None = None
) -> tuple[int, UUID]:
    row = await (
        await conn.execute(
            "INSERT INTO viewer.change_set(edit,source,selection) VALUES(%s,%s,%s) RETURNING seq,id",
            (Jsonb(edit), source, selection),
        )
    ).fetchone()
    assert row
    return row


def describe(edit: Edit) -> dict[str, Any]:
    return {"kind": edit.kind, "subject": edit.subject, "value": edit.value}


async def put(conn: AsyncConnection, seq: int, edit: Edit, items: Sequence[int | None]) -> None:
    """Give one slot on each item its new value, and write the history. Needs the lock.

    It replaces whatever is there. For a guarded kind the caller must first check, under the same
    lock, that the value is the one its writer saw.
    """
    values = {
        "set": seq,
        "kind": edit.kind,
        "subject": edit.subject,
        "source": edit.source,
        "value": None if edit.value is None else Jsonb(edit.value),
        "items": list(items),
    }
    rows = await conn.execute(
        """INSERT INTO viewer.change(change_set,kind,subject,source,item,before,after,result)
        SELECT %(set)s,%(kind)s,%(subject)s,%(source)s,w.item,e.value,%(value)s::jsonb,
            CASE WHEN e.value IS NOT DISTINCT FROM %(value)s::jsonb THEN 'unchanged' ELSE 'done' END
        FROM unnest(%(items)s::bigint[]) WITH ORDINALITY w(item,place)
        LEFT JOIN viewer.edit e ON e.kind=%(kind)s AND e.subject=%(subject)s
            AND e.source=%(source)s AND coalesce(e.item,0)=coalesce(w.item,0)
        ORDER BY w.place ON CONFLICT DO NOTHING RETURNING item""",
        values,
    )
    # Two keys of a frozen list can come to mean one item. It is changed once.
    values["items"] = [item async for (item,) in rows]
    if edit.value is None:
        await conn.execute(
            """DELETE FROM viewer.edit WHERE kind=%(kind)s AND subject=%(subject)s
            AND source=%(source)s AND coalesce(item,0) IN
                (SELECT coalesce(w,0) FROM unnest(%(items)s::bigint[]) w)""",
            values,
        )
        return
    await conn.execute(
        """INSERT INTO viewer.edit(kind,subject,source,item,value)
        SELECT %(kind)s,%(subject)s,%(source)s,w,%(value)s::jsonb FROM unnest(%(items)s::bigint[]) w
        ON CONFLICT(kind,subject,source,(coalesce(item,0))) DO UPDATE
        SET value=excluded.value,at=excluded.at WHERE edit.value<>excluded.value""",
        values,
    )


async def save(
    conn: AsyncConnection, edit: Edit, items: Sequence[int | None], was: Any = None
) -> UUID:
    """One change to a few items at once. "was" is the value that the writer started from."""
    await lock(conn)
    if KINDS[edit.kind].guarded:
        known = [None if value is None else Jsonb(value) for value in (was, edit.value)]
        rows = await conn.execute(
            """SELECT e.value FROM unnest(%s::bigint[]) w LEFT JOIN viewer.edit e
            ON e.kind=%s AND e.subject=%s AND e.source=%s AND coalesce(e.item,0)=coalesce(w,0)
            WHERE e.value IS DISTINCT FROM %s::jsonb AND e.value IS DISTINCT FROM %s::jsonb""",
            (list(items), edit.kind, edit.subject, edit.source, *known),
        )
        if other := await rows.fetchone():
            raise Outdated(edit.value, other[0])
    seq, public = await new_set(conn, describe(edit), edit.source)
    await put(conn, seq, edit, items)
    return public


async def move(
    conn: AsyncConnection, seq: int, only: list[int] | None, side: Literal["before", "after"]
) -> None:
    """Point the items of link changes at the place on one side of the change."""
    await conn.execute(
        f"""UPDATE viewer.item i SET key=c.v->>'key',recording=(c.v->>'recording')::uuid,
            kind=c.v->>'kind',protocol=c.v->>'protocol',freq_hz=(c.v->>'freq_hz')::bigint,
            t=(c.v->>'t')::timestamptz,sample=(c.v->>'sample')::bigint,event=0,alone=false,
            state=%(state)s,reason=%(reason)s
        FROM (SELECT id,item,{side} AS v FROM viewer.change
            WHERE change_set=%(set)s AND kind='link') c
        WHERE i.id=c.item AND (%(only)s::bigint[] IS NULL OR c.id=ANY(%(only)s))""",
        {
            "set": seq,
            "only": only,
            "state": "linked" if side == "after" else "look",
            "reason": None if side == "after" else "You undid its link to another item.",
        },
    )


Action = Literal["undo", "redo"]


async def turn(
    conn: AsyncConnection, seq: int, action: Action, attempt: int, after: int = 0
) -> tuple[int, int]:
    """Undo or redo one batch of a set. Return how many changes were looked at, and the last one.

    Needs the lock. A change that cannot be turned stays as it is and says why. Reconcile the items
    first (see items.py), or a value could come back on a key that is gone.
    """
    # The value it must find, the value it leaves, and the results before and after.
    found, left, old, new = (
        ("after", "before", "done", "undone")
        if action == "undo"
        else ("before", "after", "undone", "done")
    )
    rows = await (
        await conn.execute(
            f"""SELECT c.id,
                CASE WHEN c.kind='link' THEN (i.key,i.recording)
                    IS NOT DISTINCT FROM (c.{found}->>'key',(c.{found}->>'recording')::uuid)
                ELSE e.value IS NOT DISTINCT FROM c.{found} END
                AND NOT EXISTS(SELECT FROM viewer.change l WHERE l.kind=c.kind
                    AND l.subject=c.subject AND coalesce(l.item,0)=coalesce(c.item,0)
                    AND (l.source=c.source OR c.kind='link') AND l.id>c.id AND l.result='done')
                AND NOT EXISTS(SELECT FROM viewer.item x WHERE c.kind='link'
                    AND x.key=c.{left}->>'key' AND x.recording=(c.{left}->>'recording')::uuid)
            FROM viewer.change c LEFT JOIN viewer.item i ON i.id=c.item
            LEFT JOIN viewer.edit e ON e.kind=c.kind AND e.subject=c.subject
                AND e.source=c.source AND coalesce(e.item,0)=coalesce(c.item,0)
            WHERE c.change_set=%s AND c.result=%s AND c.id>%s ORDER BY c.id LIMIT %s""",
            (seq, old, after, BATCH),
        )
    ).fetchall()
    if not rows:
        return 0, after
    free = [number for number, ok in rows if ok]
    values = {"free": free, "held": [number for number, ok in rows if not ok], "new": new}
    await conn.execute(
        f"""DELETE FROM viewer.edit e USING viewer.change c WHERE c.id=ANY(%(free)s)
        AND c.{left} IS NULL AND e.kind=c.kind AND e.subject=c.subject AND e.source=c.source
        AND coalesce(e.item,0)=coalesce(c.item,0)""",
        values,
    )
    await conn.execute(
        f"""INSERT INTO viewer.edit(kind,subject,source,item,value)
        SELECT kind,subject,source,item,{left} FROM viewer.change
        WHERE id=ANY(%(free)s) AND {left} IS NOT NULL AND kind<>'link'
        ON CONFLICT(kind,subject,source,(coalesce(item,0))) DO UPDATE
        SET value=excluded.value,at=excluded.at""",
        values,
    )
    await move(conn, seq, free, left)
    await conn.execute(
        "UPDATE viewer.change SET result=%(new)s,problem=NULL WHERE id=ANY(%(free)s)", values
    )
    await conn.execute(
        "UPDATE viewer.change SET problem='It was changed later.' WHERE id=ANY(%(held)s)", values
    )
    await conn.execute(
        "UPDATE viewer.attempt SET changed=changed+%s,remaining=remaining+%s WHERE id=%s",
        (len(free), len(values["held"]), attempt),
    )
    return len(rows), rows[-1][0]


async def begin(conn: AsyncConnection, public: UUID, action: Action) -> tuple[int, int, int]:
    """Take the lock and note an attempt. Return the set, the attempt and the number of changes."""
    await lock(conn)
    row = await (
        await conn.execute(
            """SELECT s.seq,(SELECT count(*) FROM viewer.change
                WHERE change_set=s.seq AND result=%s),
                (SELECT state FROM viewer.job WHERE id=s.job) FROM viewer.change_set s WHERE s.id=%s""",
            ("done" if action == "undo" else "undone", public),
        )
    ).fetchone()
    if not row:
        raise Problem("no_change", "There is no such change.", 404)
    seq, count, state = row
    if state in ("waiting", "running"):
        raise Problem("still_running", "This change is still being made.", 409, retry=True)
    if not count:
        raise Problem("nothing_to_do", f"There is nothing left to {action}.", 409)
    await conn.execute(
        "UPDATE viewer.change SET problem=NULL WHERE change_set=%s AND problem IS NOT NULL", (seq,)
    )
    made = await (
        await conn.execute(
            "INSERT INTO viewer.attempt(change_set,action) VALUES(%s,%s) RETURNING id",
            (seq, action),
        )
    ).fetchone()
    assert made
    return seq, made[0], count


def _summary(row: dict[str, Any]) -> str:
    made = row["done"] + row["undone"]
    if row["undone"]:
        return f"{row['undone']} of {made} undone"
    return f"{made} of {row['total']} changed"


async def history(
    conn: AsyncConnection, after: UUID | None = None, limit: int = 100, only: UUID | None = None
) -> tuple[list[dict[str, Any]], UUID | None]:
    """The newest changes, or those after one of them, and where the next page starts."""
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(
            """SELECT s.*,n.*,t.name AS tag,a.attempts,
                coalesce(l.items,n.done+n.undone+n.unchanged) AS total,
                (SELECT count(*) FROM viewer.failure f WHERE f.change_set=s.seq) AS failed
            FROM (SELECT * FROM viewer.change_set
                WHERE (%(only)s::uuid IS NULL OR id=%(only)s) AND (%(after)s::uuid IS NULL
                    OR seq<(SELECT seq FROM viewer.change_set WHERE id=%(after)s))
                ORDER BY seq DESC LIMIT %(limit)s) s
            LEFT JOIN viewer.selection l ON l.id=s.selection
            LEFT JOIN viewer.tag t ON s.edit->>'kind'='tag' AND t.id::text=s.edit->>'subject'
            CROSS JOIN LATERAL (SELECT count(*) FILTER (WHERE result='done') AS done,
                count(*) FILTER (WHERE result='undone') AS undone,
                count(*) FILTER (WHERE result='unchanged') AS unchanged,
                count(problem) AS held FROM viewer.change WHERE change_set=s.seq) n
            CROSS JOIN LATERAL (SELECT coalesce(jsonb_agg(jsonb_build_object('at',at,'action',action,
                'changed',changed,'left',remaining) ORDER BY id),'[]') AS attempts
                FROM viewer.attempt WHERE change_set=s.seq) a
            ORDER BY s.seq DESC""",
            {"only": only, "after": after, "limit": limit + 1},
        )
        rows = await cursor.fetchall()
    sets = [
        {
            "id": str(row["id"]),
            "at": stamp(row["at"]),
            "source": row["source"],
            "edit": row["edit"] | ({"tag": row["tag"]} if row["tag"] else {}),
            "job": str(row["job"]) if row["job"] else None,
            "summary": _summary(row),
            "counts": {
                name: row[name]
                for name in ("total", "done", "unchanged", "undone", "held", "failed")
            },
            "attempts": row["attempts"],
        }
        for row in rows[:limit]
    ]
    return sets, rows[limit - 1]["id"] if len(rows) > limit else None


async def details(
    conn: AsyncConnection, public: UUID, *, held: bool = False, skip: int = 0, limit: int = 100
) -> dict[str, Any]:
    """One change with each item's value before and after, and its result."""
    sets, _ = await history(conn, only=public)
    if not sets:
        raise Problem("no_change", "There is no such change.", 404)
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(
            """SELECT i.key,i.recording,i.t,i.freq_hz,i.kind AS type,c.kind,c.subject,c.before,
                c.after,c.result,c.problem
            FROM viewer.change c JOIN viewer.change_set s ON s.seq=c.change_set
            LEFT JOIN viewer.item i ON i.id=c.item
            WHERE s.id=%s AND (NOT %s OR c.problem IS NOT NULL) ORDER BY c.id OFFSET %s LIMIT %s""",
            (public, held, skip, limit),
        )
        rows = await cursor.fetchall()
        await cursor.execute(
            """SELECT f.key,f.recording,f.problem,e.value AS current FROM viewer.failure f
            JOIN viewer.change_set s ON s.seq=f.change_set
            LEFT JOIN viewer.edit e ON e.kind=s.edit->>'kind' AND e.subject=s.edit->>'subject'
                AND e.source=s.source AND coalesce(e.item,0)=f.item
            WHERE s.id=%s ORDER BY f.place LIMIT %s""",
            (public, limit),
        )
        failed = await cursor.fetchall()
    changes = []
    for row in rows:
        item = {name: row.pop(name) for name in ("key", "recording", "t", "freq_hz", "type")}
        if item["key"]:
            item |= {"recording": item["recording"].hex, "t": stamp(item["t"])}
        changes.append({"item": item if item["key"] else None} | row)
    for row in failed:
        row["recording"] = row["recording"].hex
    return sets[0] | {"changes": changes, "failures": failed}
