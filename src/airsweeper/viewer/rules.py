"""Preview and apply automatic tags through the same filter and edit slots as Search.

A rule owns one tag slot per item. The slot's source is stable across versions. Its value
says which version put it there. A refusal is a separate slot for this rule and tag.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator
from itertools import groupby
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection, AsyncServerCursor

from airsweeper.viewer import refresh
from airsweeper.viewer.edits import items, store
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.paging import stamp
from airsweeper.viewer.query import Filter, match, walk
from airsweeper.viewer.refresh import search_items

store.KINDS["rule"] = store.Kind(False, True, str, dict)
store.KINDS["veto"] = store.Kind(True, False, str, bool)

Rule = dict[str, Any]
_PAGE = 40


def stale() -> Problem:
    return Problem("stale_preview", "The rule or its results changed. Preview again.", 409)


async def saved(conn: AsyncConnection) -> list[Rule]:
    """List current definitions, including those turned off."""
    rows = await conn.execute(
        "SELECT value FROM viewer.edit WHERE kind='rule' ORDER BY lower(value->>'name'),subject"
    )
    return [rule async for (rule,) in rows]


async def hold(conn: AsyncConnection) -> None:
    """Keep loads, search row rebuilds and other edits out of the compare and write."""
    # The loader takes the exclusive side of this lock in listen_search.sync.
    await conn.execute("SELECT pg_advisory_xact_lock_shared(119323301)")
    await store.lock(conn)
    await refresh.hold_search(conn)
    if not await store.copy_there(conn):
        raise Problem("no_copy", "The search copy is not there now.", 503, retry=True)


async def _plan(
    conn: AsyncConnection, rule: Rule, recording: UUID | None, resolved: list[str] | None
) -> tuple[bytes, Rule]:
    """One ordered stream of matches and previous assignments, even on a tag rename."""
    condition = "FALSE"
    values: Rule = {"rule": rule["id"], "tag": rule["tag"], "rec": recording}
    if resolved is not None:
        # The refresh worker already ran the shared predicate to convergence on this recording.
        assert recording is not None
        condition = "e.event_key=ANY(%(resolved)s::text[])"
        values["resolved"] = resolved
    elif rule["enabled"]:
        compiled = await match.compile(conn, Filter.read(rule["filter"]))
        condition = f"({compiled.where or 'TRUE'}) AND {await walk.candidates(conn, compiled)}"
        values.update(compiled.params)
    query = f"""WITH target AS (SELECT id::text AS tag FROM viewer.tag WHERE lower(name)=lower(%(tag)s)),
        hits AS (SELECT e.event_key AS key,r.uid AS recording,e.kind::text,e.t,e.freq_hz
            FROM event e JOIN recording r ON r.id=e.recording_id
            WHERE (%(rec)s::uuid IS NULL OR e.recording_id=(SELECT id FROM recording WHERE uid=%(rec)s))
                AND {condition}),
        owned AS (SELECT i.key,i.recording,i.kind,i.t,i.freq_hz,d.subject,d.value
            FROM viewer.edit d JOIN viewer.item i ON i.id=d.item
            WHERE d.kind='tag' AND d.source=%(rule)s
            AND (%(rec)s::uuid IS NULL OR i.recording=%(rec)s)
            AND EXISTS(SELECT FROM event e
                WHERE e.recording_id=(SELECT id FROM recording WHERE uid=i.recording)
                AND e.uid=left(i.key,32)::uuid AND e.event_key=i.key OFFSET 0))
        SELECT key,recording,coalesce(h.kind,o.kind),coalesce(h.t,o.t),coalesce(h.freq_hz,o.freq_hz),
            h.key IS NOT NULL,o.subject,o.value,o.subject=(SELECT tag FROM target),
            EXISTS(SELECT FROM viewer.edit d WHERE d.item=i.id AND d.kind='tag'
                AND d.subject=(SELECT tag FROM target) AND d.source<>%(rule)s),
            EXISTS(SELECT FROM viewer.edit d WHERE d.item=i.id AND d.kind='veto'
                AND d.source=%(rule)s AND d.subject=(SELECT tag FROM target))
        FROM hits h FULL JOIN owned o USING(key,recording)
        LEFT JOIN viewer.item i USING(key,recording) ORDER BY 4 DESC,1 DESC,2 DESC,7"""
    return query.encode(), values


async def _batches(cursor: AsyncServerCursor) -> AsyncIterator[list[list[tuple]]]:
    """One group per public item. Partial undo can restore several old tags for one rule."""
    tail: list[tuple] = []
    while rows := await cursor.fetchmany(store.BATCH):
        groups = [list(group) for _, group in groupby(tail + rows, key=lambda row: row[:2])]
        tail = groups.pop()  # the last item's slots can continue in the next fetch
        if groups:
            yield groups
    if tail:
        yield [tail]


def _fingerprint(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()


async def evaluate(
    conn: AsyncConnection,
    rule: Rule,
    old: Rule | None,
    *,
    save: bool = False,
    token: str = "",
    recording: UUID | None = None,
    resolved: list[str] | None = None,
    after: str = "",
) -> Rule:
    """Stream a preview or commit its exact delta. A mismatch rolls back the entire transaction.

    A load checks just its recording. An interactive save checks the complete set, not just the
    page the owner saw. Nothing is frozen in the edit database by looking at a preview.
    """
    await conn.execute("SET LOCAL jit=off")
    digest = hashlib.sha256(_fingerprint([old, rule]))
    source = rule["id"]
    provenance = {key: rule[key] for key in ("name", "version")}
    lists: dict[str, dict[str, Any]] = {
        name: {"count": 0, "items": [], "more": False}
        for name in ("add", "remove", "already", "excluded")
    }
    seq = public = tag = None
    query, values = await _plan(conn, rule, recording, resolved)
    checking = save and recording is None
    async with conn.cursor(name="rule_plan", scrollable=checking) as cursor:
        await cursor.execute(query, values)
        if checking:
            # Check every key before writing anything. Rewind this same ordered result,
            # not a second search whose matches our own edits could change.
            async for row in cursor:
                digest.update(_fingerprint(row))
            if token != digest.hexdigest():
                raise stale()
            await cursor.scroll(0, mode="absolute")
        async for batch in _batches(cursor):
            writes: dict[str, list[store.Place]] = {}
            for slots in batch:
                key, rec, kind, time, hz, hit, *_, other, veto = slots[0]
                groups = []
                previous = None
                for row in slots:
                    if not save:
                        digest.update(_fingerprint(row))
                    subject, value, target = row[6:9]
                    if target:
                        previous = value
                    if subject and not (hit and target and not veto):
                        writes.setdefault(subject, []).append((key, rec))
                        if not groups:
                            groups.append("remove")
                same = previous is not None
                if hit:
                    groups.append("excluded" if veto else "already" if same or other else "add")
                    if not veto and (not same or previous != provenance):
                        writes.setdefault("add", []).append((key, rec))
                for group in groups:
                    part = lists[group]
                    part["count"] += 1
                    if not after:
                        if len(part["items"]) < _PAGE:
                            part["items"].append(
                                {
                                    "key": key,
                                    "recording": rec.hex,
                                    "kind": kind,
                                    "t": stamp(time),
                                    "freq_hz": hz,
                                    "shared": other,
                                }
                            )
                        else:
                            part["more"] = True
                if after == key + rec.hex:
                    after = ""
            if not save or not writes:
                continue
            if seq is None:
                seq, public = await store.new_set(conn, {"kind": "rule", **provenance}, source)
            for action, places in writes.items():
                known = await items.locate(conn, places)
                if len(known) != len(places):
                    raise stale()
                if action == "add":
                    tag = tag or await store.tag(conn, rule["tag"])
                    # locate() may just have followed an owner's refusal to a new key.
                    if await (
                        await conn.execute(
                            """SELECT 1 FROM viewer.edit WHERE kind='veto' AND subject=%s
                        AND source=%s AND item=ANY(%s) LIMIT 1""",
                            (tag, source, list(known.values())),
                        )
                    ).fetchone():
                        raise stale()
                    edit = store.Edit("tag", provenance, tag, source)
                else:
                    edit = store.Edit("tag", None, action, source)
                if await store.write(conn, seq, edit, dict.fromkeys(known.values())):
                    raise stale()
            if recording is not None:
                # The next rule reads words before the ordinary edits worker can run. A
                # first or last edit can bring a search row into existence or remove it.
                # This also runs in the trial savepoint, so its rows roll back with its tags.
                changed = {
                    (rec, UUID(hex=key[:32])) for places in writes.values() for key, rec in places
                }
                await search_items._items(conn, changed)
    for part in lists.values():
        part["after"] = None
        if part["more"]:
            last = part["items"][-1]
            part["after"] = last["key"] + last["recording"]
    signature = digest.hexdigest()
    if after or (not save and token and token != signature):
        raise stale()
    if save and rule != old:
        if seq is None:
            seq, public = await store.new_set(conn, {"kind": "rule", **provenance}, source)
        if await store.write(conn, seq, store.Edit("rule", rule, source), {None: old}):
            raise stale()
    return {
        "rule": rule,
        "lists": lists,
        "token": signature,
        "change": str(public) if public else None,
    }


async def veto(
    conn: AsyncConnection, source: str, tag: str, place: store.Place, version: int
) -> UUID:
    """Take off one automatic tag and remember why, in a single undoable change."""
    await store.lock(conn)
    number = (await items.locate(conn, [place])).get(place)
    row = await (
        await conn.execute(
            "SELECT value FROM viewer.edit WHERE kind='tag' AND source=%s AND subject=%s AND item=%s",
            (source, tag, number),
        )
    ).fetchone()
    if not row or row[0]["version"] != version:
        raise stale()
    seq, public = await store.new_set(conn, {"kind": "veto", **row[0]}, "hand")
    for edit in (store.Edit("tag", None, tag, source), store.Edit("veto", True, tag, source)):
        if await store.write(conn, seq, edit, {number: None}):
            raise stale()
    return public
