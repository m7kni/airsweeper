"""Make, undo and redo changes, and read their history.

A slot is a kind, a subject, a source and an item. A change that gave its slot a new value is "in
force" until it is undone. It can be undone only while no later change to the slot is in force, and
redone only on the value it started from. The same tag from the owner and from a rule are two slots.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from airsweeper.viewer.edits import tag_refs
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.ids import Identity
from airsweeper.viewer.paging import stamp

_LOCK = 319000402
BATCH = 500


async def lock(conn: AsyncConnection) -> None:
    """Hold off every other edit until this transaction ends."""
    await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK,))


@dataclass(frozen=True, slots=True)
class Receipt:
    """A client's key bound to one request in this edit store."""

    key: str
    fingerprint: bytes

    async def previous(self, conn: AsyncConnection) -> tuple[int, bytes] | None:
        """Keep the edit lock from lookup through saving the reply in this transaction."""
        await lock(conn)
        await conn.execute("DELETE FROM viewer.idempotency WHERE expires <= statement_timestamp()")
        row = await (
            await conn.execute(
                "SELECT fingerprint,status,reply FROM viewer.idempotency WHERE key=%s", (self.key,)
            )
        ).fetchone()
        if not row:
            return None
        if row[0] != self.fingerprint:
            raise Problem(
                "idempotency_conflict",
                "This Idempotency-Key was used for a different request. Use a new key.",
                409,
            )
        return row[1], row[2]

    async def save(self, conn: AsyncConnection, status: int, reply: bytes) -> None:
        """Remember the original answer, not a reference to mutable history."""
        await conn.execute(
            "INSERT INTO viewer.idempotency(key,fingerprint,status,reply) VALUES(%s,%s,%s,%s)",
            (self.key, self.fingerprint, status, reply),
        )


def _flag(value: Any) -> Any:
    if value is not True:
        raise Problem("bad_value", "This can only be on or off.")
    return value


def _text(value: Any) -> Any:
    if not isinstance(value, str) or "\0" in value:
        raise Problem("bad_value", "This must be text.")
    return value.strip() or None


def _entity(value: Any) -> str | None:
    name = _text(value)
    if name and len(name) > 120:
        raise Problem("bad_value", "Use at most 120 characters for an entity name.")
    return name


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
    "boundary": Kind(True, True, _nothing, lambda value: value),
    "correction": Kind(True, True, _needed, lambda value: value),
    "name": Kind(False, True, lambda subject: str(Identity.parse(subject)), _text),
    "entity": Kind(False, True, lambda subject: str(Identity.parse(subject)), _entity),
    "saved_search": Kind(False, True, _needed, lambda value: value),
    "bookmark": Kind(False, True, _needed, lambda value: value),
    "catalogue": Kind(False, True, _needed, lambda value: value),
    "collection": Kind(False, True, _needed, lambda value: value),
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
        # Rule tags carry their provenance in the value, so undo restores it too.
        if self.kind == "tag" and self.source != "hand" and isinstance(self.value, dict):
            UUID(self.source)
            _needed(self.value["name"])
            if not isinstance(self.value["version"], int):
                raise Problem("bad_version", "A rule needs a version number.")
        elif self.value is not None:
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


def stale_tag() -> Problem:
    return Problem("stale_tag", "The tag or its uses changed. Refresh and preview again.", 409)


async def change_tag(
    conn: AsyncConnection, subject: str, about: dict[str, Any], refs: list[tuple]
) -> UUID:
    """Apply a checked shared tag change under the lock held since its preview was rechecked."""
    seq, public = await new_set(
        conn, {"kind": "tag_management", "subject": subject, "value": about}, "hand"
    )
    for kind, ref, before, after in refs:
        if kind == "follow":
            await conn.execute(
                "UPDATE viewer.follow SET filters=%s,revision=gen_random_uuid() WHERE id=%s",
                (Jsonb(after), ref),
            )
        elif await write(conn, seq, Edit(kind, after, ref), {None: before}):
            raise stale_tag()
    if about["action"] == "rename":
        await conn.execute("UPDATE viewer.tag SET name=%s WHERE id=%s", (about["new"], subject))
    else:
        await _retire_tag(conn, seq, subject, about["target"])
    return public


async def _retire_tag(conn: AsyncConnection, seq: int, old: str, target: str | None) -> None:
    # These are existing memberships, including ones awaiting relinking. Move
    # them without looking up an event or changing the original source and time.
    if target:
        clashes = await conn.execute(
            """SELECT 1 FROM viewer.edit a JOIN viewer.edit b USING(item,source)
            WHERE a.subject=%s AND b.subject=%s AND a.kind IN ('tag','veto') AND b.kind IN ('tag','veto')
            AND (a.kind<>b.kind OR a.value<>b.value) LIMIT 1""",
            (old, target),
        )
        if await clashes.fetchone():
            raise Problem(
                "tag_conflict", "Resolve conflicting rule tags or exclusions before merging.", 409
            )
        # History must own every incoming slot, even when the target already
        # has its value. Otherwise an older Undo can remove the merged copy.
        # A rule exclusion owns two slots: the veto and the absence of its tag.
        await conn.execute(
            """WITH incoming AS MATERIALIZED (
                SELECT kind,source,item,value,at FROM viewer.edit
                WHERE kind IN ('tag','veto') AND subject=%(old)s),
            added AS (
                INSERT INTO viewer.edit(kind,subject,source,item,value,at)
                SELECT kind,%(target)s,source,item,value,at FROM incoming ON CONFLICT DO NOTHING),
            slots AS (
                SELECT kind,source,item,value FROM incoming
                UNION ALL SELECT 'tag',v.source,v.item,NULL FROM incoming v WHERE v.kind='veto'
                    AND NOT EXISTS(SELECT FROM incoming t WHERE t.kind='tag'
                        AND t.source=v.source AND t.item=v.item))
            INSERT INTO viewer.change(change_set,kind,subject,source,item,before,after,result)
            SELECT %(seq)s,s.kind,%(target)s,s.source,s.item,e.value,s.value,'done'
            FROM slots s LEFT JOIN viewer.edit e ON e.subject=%(target)s AND e.kind=s.kind
                AND e.source=s.source AND e.item=s.item""",
            {"target": target, "old": old, "seq": seq},
        )
    await conn.execute(
        """WITH removed AS (
        DELETE FROM viewer.edit WHERE kind IN ('tag','veto') AND subject=%s RETURNING *)
        INSERT INTO viewer.change(change_set,kind,subject,source,item,before,result)
        SELECT %s,kind,subject,source,item,value,'done' FROM removed""",
        (old, seq),
    )
    await conn.execute("DELETE FROM viewer.tag WHERE id=%s", (old,))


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


GONE = "This item is not in the search copy now."
LATER = "It was changed later."
# On the "Needs a look" list: in doubt, and with an edit to decide about. "i" is viewer.item.
LISTED = "(i.state='look' AND EXISTS(SELECT FROM viewer.edit x WHERE x.item=i.id))"


async def copy_there(conn: AsyncConnection) -> bool:
    """Whether there is a search copy to look in. While it is rebuilt there may be none."""
    row = await (
        await conn.execute(
            """SELECT EXISTS(SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='radio' AND c.relname='event'
                AND has_schema_privilege(n.oid,'USAGE') AND has_table_privilege(c.oid,'SELECT'))"""
        )
    ).fetchone()
    return row == (True,)


Place = tuple[str, UUID]  # the key and the recording of an item

# Keep each saved key paired with its recording. OFFSET 0 stops PostgreSQL
# flattening the lookup into a scan of every monthly frame partition.
KEYED_EVENT = """LATERAL (SELECT * FROM radio.event e
    WHERE e.recording_id=r.id AND e.uid=left({w}.key,32)::uuid
        AND e.event_key={w}.key OFFSET 0) e ON true"""


async def _there(conn: AsyncConnection, places: Collection[Place]) -> set[Place]:
    """Which of these places hold an item in the search copy now."""
    if not places or not await copy_there(conn):
        return set()
    rows = await conn.execute(
        f"""SELECT w.key,w.recording FROM unnest(%s::text[],%s::uuid[]) w(key,recording)
        JOIN radio.recording r ON r.uid=w.recording JOIN {KEYED_EVENT.format(w="w")}""",
        ([key for key, _ in places], [uid for _, uid in places]),
    )
    return {(key, uid) async for key, uid in rows}


@dataclass(frozen=True, slots=True)
class Left:
    """An item that a write left alone, and the value that it still has."""

    problem: str
    current: Any


def _channel_name_aliases(subject: str) -> list[str]:
    """Every stored spelling of a channel name subject, canonical first."""
    # Imported here because match reads refresh, which reads this store.
    from airsweeper.viewer.query.match import name_aliases

    return name_aliases(subject)


async def _current_channel_name(conn: AsyncConnection, aliases: list[str]) -> Any:
    """The name readers show for a channel, across every protocol spelling of its tuning."""
    row = await (
        await conn.execute(
            """SELECT n.name FROM viewer.name n WHERE n.identity=ANY(%s)
            ORDER BY n.at DESC,n.identity DESC LIMIT 1""",
            (aliases,),
        )
    ).fetchone()
    return row[0] if row else None


async def _write_channel_name(
    conn: AsyncConnection,
    seq: int,
    edit: Edit,
    expect: Mapping[int | None, Any],
    aliases: list[str],
) -> dict[int | None, Left]:
    """Write one logical channel name, removing every other protocol spelling of the tuning."""
    if any(item is not None for item in expect):
        raise Problem("bad_items", "This kind of change does not fit what it is made on.")
    if not expect:
        return {}
    was = expect[None]
    row = await (
        await conn.execute(
            """SELECT value FROM viewer.edit WHERE kind='name' AND subject=%s
            AND source=%s AND item IS NULL""",
            (edit.subject, edit.source),
        )
    ).fetchone()
    exact = row[0] if row else None
    if exact != edit.value and exact != was:
        return {None: Left(LATER, exact)}
    current = await _current_channel_name(conn, aliases)
    before = None if current is None else Jsonb(current)
    after = None if edit.value is None else Jsonb(edit.value)
    result = "unchanged" if current == edit.value else "done"
    await conn.execute(
        """INSERT INTO viewer.change(change_set,kind,subject,source,item,before,after,result)
        VALUES (%(set)s,'name',%(subject)s,%(source)s,NULL,%(before)s::jsonb,
            %(after)s::jsonb,%(result)s)
        ON CONFLICT DO NOTHING""",
        {
            "set": seq,
            "subject": aliases[0],
            "source": edit.source,
            "before": before,
            "after": after,
            "result": result,
        },
    )
    await conn.execute("DELETE FROM viewer.edit WHERE kind='name' AND subject=ANY(%s)", (aliases,))
    if edit.value is not None:
        await conn.execute(
            """INSERT INTO viewer.edit(kind,subject,source,item,value)
            VALUES ('name',%s,%s,NULL,%s)""",
            (edit.subject, edit.source, after),
        )
    return {}


async def write(
    conn: AsyncConnection,
    seq: int,
    edit: Edit,
    expect: Mapping[int | None, Any],
    *,
    listed: bool = False,
) -> dict[int | None, Left]:
    """Give one slot on each item its new value, and write the history.

    "expect" holds the value that the writer saw on each item. This is the only way to set a
    value, and it makes every check itself, under the lock. An item is left alone, and returned,
    if it is not in the search copy now or if its note, name or correction is another one by now.
    "listed" also lets an edit be removed from a gone item that is on the "Needs a look" list.
    """
    await lock(conn)
    kind = KINDS[edit.kind]
    if edit.kind in ("tag", "veto") and edit.value is not None:
        # A retry of an old selection must not create an orphan after a merge or deletion.
        exists = await conn.execute("SELECT 1 FROM viewer.tag WHERE id::text=%s", (edit.subject,))
        if not await exists.fetchone():
            return {item: Left("The tag was merged or deleted.", None) for item in expect}
    if edit.kind == "name":
        aliases = _channel_name_aliases(edit.subject)
        if len(aliases) > 1:
            return await _write_channel_name(conn, seq, edit, expect, aliases)
    values = {
        "set": seq,
        "kind": edit.kind,
        "subject": edit.subject,
        "source": edit.source,
        "value": None if edit.value is None else Jsonb(edit.value),
        "items": list(expect),
        "expect": Jsonb(list(expect.values())),
    }
    rows = await (
        await conn.execute(
            f"""SELECT w.item,i.key,i.recording,coalesce({LISTED},false),e.value,
                e.value IS DISTINCT FROM %(value)s::jsonb AND e.value IS DISTINCT FROM
                    nullif(%(expect)s::jsonb->(w.place::int-1),'null')
            FROM unnest(%(items)s::bigint[]) WITH ORDINALITY w(item,place)
            LEFT JOIN viewer.item i ON i.id=w.item
            LEFT JOIN viewer.edit e ON e.kind=%(kind)s AND e.subject=%(subject)s
                AND e.source=%(source)s AND coalesce(e.item,0)=coalesce(w.item,0)
            ORDER BY w.place""",
            values,
        )
    ).fetchall()
    there = await _there(conn, {(row[1], row[2]) for row in rows if row[1]})
    left = {}
    for item, key, recording, doubtful, current, later in rows:
        may_remove = listed and doubtful and edit.value is None
        if kind.on_item != (item is not None):
            raise Problem("bad_items", "This kind of change does not fit what it is made on.")
        if kind.on_item and (key, recording) not in there and not may_remove:
            left[item] = Left(GONE, current)
        elif kind.guarded and later:
            left[item] = Left(LATER, current)
    values["items"] = [item for item in expect if item not in left]
    changed = await conn.execute(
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
    values["items"] = [item async for (item,) in changed]
    if edit.value is None:
        await conn.execute(
            """DELETE FROM viewer.edit WHERE kind=%(kind)s AND subject=%(subject)s
            AND source=%(source)s AND coalesce(item,0) IN
                (SELECT coalesce(w,0) FROM unnest(%(items)s::bigint[]) w)""",
            values,
        )
    else:
        await conn.execute(
            """INSERT INTO viewer.edit(kind,subject,source,item,value)
            SELECT %(kind)s,%(subject)s,%(source)s,w,%(value)s::jsonb
            FROM unnest(%(items)s::bigint[]) w
            ON CONFLICT(kind,subject,source,(coalesce(item,0))) DO UPDATE
            SET value=excluded.value,at=excluded.at WHERE edit.value<>excluded.value""",
            values,
        )
    return left


async def save(
    conn: AsyncConnection,
    edit: Edit,
    items: Sequence[int | None],
    was: Any = None,
    *,
    listed: bool = False,
) -> UUID:
    """One change to a few items: all of them, or an error. "was" is what the writer started from."""
    await lock(conn)
    seq, public = await new_set(conn, describe(edit), edit.source)
    left = await write(conn, seq, edit, dict.fromkeys(items, was), listed=listed)
    # The error ends the transaction, so nothing of this change stays.
    if any(one.problem == GONE for one in left.values()):
        raise Problem("no_item", GONE, 404, retry=True)
    for one in left.values():
        raise Outdated(edit.value, one.current)
    return public


async def link(conn: AsyncConnection, links: Sequence[tuple[int, dict, dict]], source: str) -> int:
    """Move items, given with their old and new place, and write the history. Return how many.

    An item whose new place is not in the search copy now is left where it is.
    """
    await lock(conn)
    there = await _there(conn, {_place(new) for _, _, new in links})
    links = [one for one in links if _place(one[2]) in there]
    if links:
        seq, _ = await new_set(conn, {"kind": "link"}, source)
        async with conn.cursor() as cursor:
            await cursor.executemany(
                """INSERT INTO viewer.change(change_set,kind,subject,source,item,before,after,result)
                VALUES(%s,'link','',%s,%s,%s,%s,'done')""",
                [(seq, source, item, Jsonb(old), Jsonb(new)) for item, old, new in links],
            )
        await _move(conn, seq, None, "after")
    return len(links)


def _place(value: dict[str, Any]) -> Place:
    return value["key"], UUID(value["recording"])


async def _move(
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
    conn: AsyncConnection,
    seq: int,
    action: Action,
    attempt: int,
    after: int = 0,
    listed: int | None = None,
) -> tuple[int, int]:
    """Undo or redo one batch of a set. Return how many changes were looked at, and the last one.

    Like write(), it makes every check itself. A change stays as it is and says why if a later one
    is in force, or if its item is not in the search copy now. "listed" is the one item to undo
    from the "Needs a look" list, where a gone item is allowed.
    """
    await lock(conn)
    # The value it must find, the value it leaves, and the results before and after.
    found, left, old, new = (
        ("after", "before", "done", "undone")
        if action == "undo"
        else ("before", "after", "undone", "done")
    )
    rows = await (
        await conn.execute(
            f"""SELECT c.id,c.kind,i.key,i.recording,c.{left},
                c.item=%s AND {LISTED},
                CASE WHEN c.kind='link' THEN (i.key,i.recording)
                    IS NOT DISTINCT FROM (c.{found}->>'key',(c.{found}->>'recording')::uuid)
                ELSE e.value IS NOT DISTINCT FROM c.{found} END
                AND (c.kind NOT IN ('tag','veto') OR c.{left} IS NULL
                    OR EXISTS(SELECT FROM viewer.tag t WHERE t.id::text=c.subject))
                AND NOT EXISTS(SELECT FROM viewer.change l WHERE l.kind=c.kind
                    AND l.subject=c.subject AND coalesce(l.item,0)=coalesce(c.item,0)
                    AND (l.source=c.source OR c.kind='link') AND l.id>c.id AND l.result='done')
                AND NOT EXISTS(SELECT FROM viewer.item x WHERE c.kind='link'
                    AND x.key=c.{left}->>'key' AND x.recording=(c.{left}->>'recording')::uuid)
            FROM viewer.change c LEFT JOIN viewer.item i ON i.id=c.item
            LEFT JOIN viewer.edit e ON e.kind=c.kind AND e.subject=c.subject
                AND e.source=c.source AND coalesce(e.item,0)=coalesce(c.item,0)
            WHERE c.change_set=%s AND c.result=%s AND c.id>%s
                AND (%s::bigint IS NULL OR c.item=%s) ORDER BY c.id LIMIT %s""",
            (listed, seq, old, after, listed, listed, BATCH),
        )
    ).fetchall()
    if not rows:
        return 0, after
    # Channel names share one logical slot across protocol spellings. History records that
    # canonical slot, while a value may still live under the spelling that was written.
    channel: dict[int, tuple[list[str], str, Any]] = {}
    channel_free: dict[int, bool] = {}
    name_ids = [row[0] for row in rows if row[1] == "name"]
    if name_ids:
        changes = await conn.execute(
            f"""SELECT id,subject,source,{found} FROM viewer.change
            WHERE id=ANY(%s)""",
            (name_ids,),
        )
        async for number, subject, source, expected in changes:
            aliases = _channel_name_aliases(subject)
            if len(aliases) > 1:
                channel[number] = (aliases, source, expected)
        for number, (aliases, source, expected) in channel.items():
            if await _current_channel_name(conn, aliases) != expected:
                channel_free[number] = False
                continue
            later_exists = await (
                await conn.execute(
                    """SELECT EXISTS(SELECT FROM viewer.change l WHERE l.kind='name'
                    AND l.subject=ANY(%s) AND l.source=%s AND l.item IS NULL
                    AND l.id>%s AND l.result='done')""",
                    (aliases, source, number),
                )
            ).fetchone()
            channel_free[number] = not (later_exists and later_exists[0])
    # Where each item must be for the change to count: a redone link needs its target. An undone
    # link needs nothing, because it puts the item back on the list.
    needs: dict[int, Place] = {}
    for number, kind, key, recording, value, doubtful, _ in rows:
        if kind == "link" and action == "redo":
            needs[number] = _place(value)
        elif kind != "link" and key and not (doubtful and action == "undo"):
            needs[number] = (key, recording)
    there = await _there(conn, set(needs.values()))
    gone = [number for number, place in needs.items() if place not in there]
    gone_set = set(gone)
    later = []
    for row in rows:
        number = row[0]
        if number in gone_set:
            continue
        free_slot = channel_free.get(number, row[-1])
        if not free_slot:
            later.append(number)
    # A definition absent during a tag change got no later slot write. Consult
    # the shared change log under the same lock, not today's dictionary: a
    # newly created tag may have the retired name but not its exclusions.
    restoring = [
        (number, value)
        for number, kind, _, _, value, _, free_slot in rows
        if free_slot and kind in ("rule", "saved_search") and value is not None
    ]
    stale = []
    if restoring:
        changes = await conn.execute(
            """SELECT edit->'value'->>'old',edit->'value'->>'new' FROM viewer.change_set
            WHERE seq>%s AND edit->>'kind'='tag_management'""",
            (seq,),
        )
        retired = {
            name.lower()
            async for name, replacement in changes
            if not replacement or name.lower() != replacement.lower()
        }
        if retired:
            stale = [
                number for number, value in restoring if tag_refs.rewrite(value, retired) is None
            ]
    held = {*gone, *later, *stale}
    free = [row[0] for row in rows if row[0] not in held]
    plain_free = [number for number in free if number not in channel]
    values = {"free": plain_free, "new": new}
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
    left_values = {row[0]: row[4] for row in rows}
    for number in free:
        if number not in channel:
            continue
        aliases, source, _ = channel[number]
        await conn.execute(
            "DELETE FROM viewer.edit WHERE kind='name' AND subject=ANY(%s)", (aliases,)
        )
        left_value = left_values[number]
        if left_value is not None:
            await conn.execute(
                """INSERT INTO viewer.edit(kind,subject,source,item,value)
                VALUES ('name',%s,%s,NULL,%s)""",
                (aliases[0], source, Jsonb(left_value)),
            )
    await _move(conn, seq, free, left)
    await conn.execute(
        "UPDATE viewer.change SET result=%(new)s,problem=NULL WHERE id=ANY(%(free)s)",
        {"free": free, "new": new},
    )
    for problem, numbers in (
        (GONE, gone),
        (LATER, later),
        ("A tag in this definition was renamed, merged or deleted.", stale),
    ):
        if not numbers:
            continue
        await conn.execute(
            "UPDATE viewer.change SET problem=%s WHERE id=ANY(%s)", (problem, numbers)
        )
    await conn.execute(
        "UPDATE viewer.attempt SET changed=changed+%s,remaining=remaining+%s WHERE id=%s",
        (len(free), len(held), attempt),
    )
    return len(rows), rows[-1][0]


async def begin(
    conn: AsyncConnection, public: UUID, action: Action, item: int | None = None
) -> tuple[int, int, int]:
    """Take the lock and note an attempt. Return the set, the attempt and the number of changes.

    With "item", only the changes to that one count.
    """
    await lock(conn)
    row = await (
        await conn.execute(
            """SELECT s.seq,(SELECT count(*) FROM viewer.change
                WHERE change_set=s.seq AND result=%s AND (%s::bigint IS NULL OR item=%s)),
                (SELECT state FROM viewer.job WHERE id=s.job),s.edit->>'kind' FROM viewer.change_set s WHERE s.id=%s""",
            ("done" if action == "undo" else "undone", item, item, public),
        )
    ).fetchone()
    if not row:
        raise Problem("no_change", "There is no such change.", 404)
    seq, count, state, kind = row
    if kind == "tag_management":
        # A slot-by-slot undo cannot also restore the dictionary and follow filters.
        raise Problem("shared_tag", "A shared tag change cannot be undone in parts.", 409)
    if state in ("waiting", "running"):
        raise Problem("still_running", "This change is still being made.", 409, retry=True)
    if not count:
        raise Problem("nothing_to_do", f"There is nothing left to {action}.", 409)
    await conn.execute(
        """UPDATE viewer.change SET problem=NULL WHERE change_set=%s AND problem IS NOT NULL
        AND (%s::bigint IS NULL OR item=%s)""",
        (seq, item, item),
    )
    made = await (
        await conn.execute(
            "INSERT INTO viewer.attempt(change_set,action) VALUES(%s,%s) RETURNING id",
            (seq, action),
        )
    ).fetchone()
    assert made
    return seq, made[0], count


async def latest_undoable(conn: AsyncConnection) -> UUID | None:
    """Find the latest hand change in force, holding the edit lock until the caller undoes it."""
    await lock(conn)
    row = await (
        await conn.execute(
            """SELECT s.id FROM viewer.change_set s LEFT JOIN viewer.job j ON j.id=s.job
            WHERE s.source='hand' AND s.edit->>'kind' IS DISTINCT FROM 'tag_management' AND (j.state IS NULL OR j.state NOT IN ('waiting','running'))
            AND EXISTS(SELECT FROM viewer.change c WHERE c.change_set=s.seq AND c.result='done')
            ORDER BY s.seq DESC LIMIT 1"""
        )
    ).fetchone()
    return row[0] if row else None


def _summary(row: dict[str, Any]) -> str:
    if row["edit"].get("kind") == "tag_management":
        about = row["edit"]["value"]
        return f"Items: {about['items']}. Saved references: {about['references']}."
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
    # A merged or deleted tag no longer joins the dictionary. Its last name
    # belongs to the management record, not a new tag with the same spelling.
    missing = {
        row["edit"]["subject"] for row in rows if row["edit"]["kind"] == "tag" and not row["tag"]
    }
    if missing:
        retired = await conn.execute(
            """SELECT DISTINCT ON (edit->>'subject') edit->>'subject',edit->'value'->>'old'
            FROM viewer.change_set WHERE edit->>'kind'='tag_management' AND edit->>'subject'=ANY(%s)
            ORDER BY edit->>'subject',seq DESC""",
            (list(missing),),
        )
        names = dict(await retired.fetchall())
        for row in rows:
            if row["edit"]["kind"] == "tag" and not row["tag"]:
                row["tag"] = names.get(row["edit"]["subject"])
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
    conn: AsyncConnection,
    public: UUID,
    *,
    held: bool = False,
    skip: int = 0,
    failure_skip: int = 0,
    limit: int = 100,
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
            WHERE s.id=%s ORDER BY f.place OFFSET %s LIMIT %s""",
            (public, failure_skip, limit),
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
