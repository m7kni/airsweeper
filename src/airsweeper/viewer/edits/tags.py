"""Checked changes to shared tag names, memberships and saved filters.

The public tag id survives a rename. A merge keeps the target id and moves each
source separately. A deletion never turns a saved condition into a wider search.
"""

from __future__ import annotations

import hashlib
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from airsweeper.viewer import rules
from airsweeper.viewer.edits import store
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.query.parse import _LONGEST, _Reader
from airsweeper.viewer.refresh import search_items


def _stale() -> Problem:
    return Problem("stale_tag", "The tag or its uses changed. Refresh and preview again.", 409)


def _replace(value: dict, old: str, new: str | None) -> dict:
    """Change only exact references, never arbitrary words or quoted message text."""

    def replace(name: str) -> str:
        if name.strip().lower() != old.lower():
            return name
        if new is None:
            raise Problem(
                "tag_used",
                "Change the rule, follow, alert or saved search using this tag before deleting it.",
                409,
            )
        return new

    def query(text: str) -> str:
        if "tag" not in text.lower() or old.lower() not in text.lower():
            return text
        for part in reversed(_Reader(text, ZoneInfo("UTC")).split()):
            if part.name != "tag":
                continue
            name = replace(part.value.strip())
            if name == part.value.strip():
                continue
            if '"' in name:
                raise Problem("bad_tag", "A tag in a typed search cannot contain a double quote.")
            token = ("-" if part.exclude else "") + f'tag:"{name}"'
            text = text[: part.start] + token + text[part.end :]
        if len(text) > _LONGEST:
            raise Problem("bad_filter", "This change would make a saved search too long.")
        return text

    def replace_list(names: list[str]) -> list[str]:
        changed = list(map(replace, names))
        return list(dict.fromkeys(changed)) if changed != names else names

    changed = value.copy()
    if "tag" in value:
        changed["tag"] = replace(value["tag"])
    if "filters" in value:
        address = value["filters"].copy()
        if "tag" in address:
            address["tag"] = replace_list(address["tag"])
        if "q" in address:
            address["q"] = list(map(query, address["q"]))
        changed["filters"] = address
    if "filter" in value:
        given = value["filter"].copy()
        for key in ("tags", "exclude_tags"):
            if key in given:
                given[key] = replace_list(given[key])
        changed["filter"] = given
    return changed


async def _references(conn: AsyncConnection, old: str, new: str | None, save: bool) -> list[tuple]:
    refs = []
    rows = await conn.execute("""SELECT kind,subject,value FROM viewer.edit
        WHERE kind IN ('rule','saved_search') ORDER BY kind,subject""")
    async for kind, subject, value in rows:
        changed = _replace(value, old, new)
        if changed != value:
            if kind == "rule":
                changed["version"] += 1
            refs.append((kind, subject, value, changed))
    statement = "SELECT id,filters FROM viewer.follow ORDER BY id"
    rows = await conn.execute((statement + (" FOR UPDATE" if save else "")).encode())
    async for key, filters in rows:
        changed = _replace({"filter": filters}, old, new)["filter"]
        if changed != filters:
            refs.append(("follow", str(key), filters, changed))
    return refs


async def _move(conn: AsyncConnection, seq: int, old: str, target: str | None) -> None:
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


async def manage(conn: AsyncConnection, key: UUID, draft: dict[str, Any], *, save: bool) -> dict:
    """Preview or apply the same dependencies under the regular rule and edit locks."""
    if save:
        await rules.hold(conn)
    rows = await conn.execute("SELECT id::text,name FROM viewer.tag ORDER BY id")
    names = {subject: name async for subject, name in rows}
    subject = str(key)
    if subject not in names:
        raise _stale()
    old = names[subject]
    action = draft.get("action")
    target = new = None
    if action == "rename":
        new = store._text(draft.get("name"))
        if not new or len(new) > 120 or new == old:
            raise Problem("bad_tag", "Choose a different name of up to 120 characters.")
        found = await conn.execute(
            "SELECT 1 FROM viewer.tag WHERE lower(name)=lower(%s) AND id<>%s", (new, key)
        )
        if await found.fetchone():
            raise Problem("tag_exists", "That tag already exists. Choose Merge instead.", 409)
    elif action == "merge":
        target = draft.get("target")
        if not isinstance(target, str) or target == subject or target not in names:
            raise Problem("bad_tag", "Choose a different existing tag.")
        new = names[target]
    elif action != "delete":
        raise Problem("bad_action", "Choose rename, merge or delete.")
    refs = await _references(conn, old, new, save)
    rows = await conn.execute(
        """SELECT count(DISTINCT item) FILTER (WHERE subject=%s),
        count(*),bit_xor(hashtextextended(ROW(kind,subject,source,item,value,at)::text,0))
        FROM viewer.edit WHERE kind IN ('tag','veto') AND subject IN (%s,%s)""",
        (subject, subject, target),
    )
    [(count, slots, fingerprint)] = await rows.fetchall()
    about = {
        "action": action,
        "old": old,
        "new": new,
        "target": target,
        "items": count,
        "references": len(refs),
    }
    token = hashlib.sha256(
        rules._fingerprint([subject, about, refs, slots, fingerprint])
    ).hexdigest()
    if not save:
        return {"token": token, **about}
    if token != draft.get("token"):
        raise _stale()
    pending = await conn.execute(
        """SELECT 1 FROM viewer.change_set s JOIN viewer.job j ON j.id=s.job
        WHERE j.state IN ('waiting','running') AND s.edit->>'kind'='tag'
        AND s.edit->>'subject' IN (%s,%s) LIMIT 1""",
        (subject, target),
    )
    if await pending.fetchone():
        raise Problem("tag_busy", "Wait for the tag edit to finish, then preview again.", 409)
    seq, public = await store.new_set(
        conn, {"kind": "tag_management", "subject": subject, "value": about}, "hand"
    )
    for kind, ref, before, after in refs:
        if kind == "follow":
            await conn.execute(
                "UPDATE viewer.follow SET filters=%s,revision=gen_random_uuid() WHERE id=%s",
                (Jsonb(after), ref),
            )
        elif await store.write(conn, seq, store.Edit(kind, after, ref), {None: before}):
            raise _stale()
    places = await conn.execute(
        """SELECT DISTINCT i.recording,left(i.key,32)::uuid FROM viewer.edit d
        JOIN viewer.item i ON d.item=i.id WHERE d.kind='tag' AND d.subject=%s""",
        (subject,),
    )
    if action == "rename":
        await conn.execute("UPDATE viewer.tag SET name=%s WHERE id=%s", (new, key))
    else:
        await _move(conn, seq, subject, target)
    await search_items._items(conn, await places.fetchall())
    return {"change": str(public)}
