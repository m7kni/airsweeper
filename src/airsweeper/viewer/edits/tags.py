"""Checked changes to shared tag names, memberships and saved filters.

The public tag id survives a rename. A merge keeps the target id and moves each
source separately. A deletion never turns a saved condition into a wider search.
"""

from __future__ import annotations

import hashlib
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection

from airsweeper.viewer import rules
from airsweeper.viewer.edits import store, tag_refs
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.refresh import search_items


def _replace(value: dict, old: str, new: str | None) -> dict:
    changed = tag_refs.rewrite(value, {old.lower()}, new)
    if changed is None:
        raise Problem(
            "tag_used",
            "Change the rule, follow, alert or saved search using this tag before deleting it.",
            409,
        )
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


async def manage(conn: AsyncConnection, key: UUID, draft: dict[str, Any], *, save: bool) -> dict:
    """Preview or apply the same dependencies under the regular rule and edit locks."""
    if save:
        await rules.hold(conn)
    rows = await conn.execute("SELECT id::text,name FROM viewer.tag ORDER BY id")
    names = {subject: name async for subject, name in rows}
    subject = str(key)
    if subject not in names:
        raise store.stale_tag()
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
        raise store.stale_tag()
    pending = await conn.execute(
        """SELECT 1 FROM viewer.change_set s JOIN viewer.job j ON j.id=s.job
        WHERE j.state IN ('waiting','running') AND s.edit->>'kind'='tag'
        AND s.edit->>'subject' IN (%s,%s) LIMIT 1""",
        (subject, target),
    )
    if await pending.fetchone():
        raise Problem("tag_busy", "Wait for the tag edit to finish, then preview again.", 409)
    places = await conn.execute(
        """SELECT DISTINCT i.recording,left(i.key,32)::uuid FROM viewer.edit d
        JOIN viewer.item i ON d.item=i.id WHERE d.kind='tag' AND d.subject=%s""",
        (subject,),
    )
    public = await store.change_tag(conn, subject, about, refs)
    await search_items._items(conn, await places.fetchall())
    return {"change": str(public)}
