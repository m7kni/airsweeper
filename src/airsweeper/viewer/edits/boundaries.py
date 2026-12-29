"""Apply the owner's boundaries to the current automatic groups, never to the radio tables."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection

from airsweeper.viewer import ids, refresh
from airsweeper.viewer.edits import items, store
from airsweeper.viewer.errors import Problem

VIEW = "viewer.conversation_boundary"


async def save(
    conn: AsyncConnection, edit: store.Edit, targets: list[int], asked: dict[str, Any]
) -> UUID:
    """Validate the pair on the server under the ordinary edit lock."""
    if not await refresh.existing(conn, VIEW):
        raise Problem("not_migrated", "Run airsweeper viewer migrate before grouping calls.", 503)
    if len(targets) != 1 or "was" not in asked:
        raise Problem("bad_boundary", "Give one call and the decision you saw there.")
    value = edit.value
    wanted = targets.copy()
    if value not in (None, "start"):
        if (
            not isinstance(value, dict)
            or set(value) != {"key", "recording"}
            or not all(isinstance(part, str) for part in value.values())
        ):
            raise Problem("bad_boundary", "Give the earlier call and its recording.")
        ref = ids.item(value["key"]), ids.recording(value["recording"])
        if len(ref[0]) != 64:
            raise Problem("bad_boundary", "Give the whole key of the earlier call.")
        known = await items.locate(conn, [ref])
        if ref not in known:
            raise Problem("no_item", store.GONE, 404)
        wanted.append(known[ref])
    rows = await (
        await conn.execute(
            f"""SELECT i.id,e.protocol_id,e.t,e.seconds,
            (SELECT party_id FROM radio.event_party WHERE event_id=e.id AND role='group' LIMIT 1),
            d.value
        FROM viewer.item i JOIN radio.recording r ON r.uid=i.recording
        JOIN {store.KEYED_EVENT.format(w="i")}
        JOIN radio.call c ON c.event_id=e.id LEFT JOIN viewer.edit d ON d.item=i.id AND d.kind='boundary'
        WHERE i.id=ANY(%s) AND i.state='linked' ORDER BY e.t,e.event_key,r.uid""",
            (wanted,),
        )
    ).fetchall()
    if len(rows) != len(set(wanted)):
        raise Problem("no_item", "Choose calls that are still visible.", 404)
    if len(wanted) == 2:
        if (
            len(rows) != 2
            or rows[-1][0] != targets[0]
            or not rows[0][1]
            or rows[0][1] != rows[1][1]
        ):
            raise Problem("bad_pair", "Choose an earlier call of the same protocol.")
        earlier, later = rows
        gap = (later[2] - earlier[2]).total_seconds() - (earlier[3] or 0)
        if (gap > 60 or earlier[4] != later[4]) and asked.get("confirm") is not True:
            raise Problem(
                "confirm_join",
                "Different talkgroups or more than a minute apart. Join anyway?",
                409,
            )
    if rows[-1][-1] != asked["was"]:
        raise store.Outdated(value, rows[-1][-1])
    return await store.save(conn, edit, targets, asked["was"])


# Resolve both ends anew. A missing end suspends a decision without deleting it.
_DECISIONS = """SELECT e.id,p.id,b.value FROM viewer.conversation_boundary b
    JOIN radio.recording r ON r.uid=b.recording
    CROSS JOIN LATERAL (SELECT id,protocol_id FROM radio.event WHERE recording_id=r.id
        AND uid=left(b.key,32)::uuid AND event_key=b.key AND kind='call' OFFSET 0) e
    LEFT JOIN radio.recording s ON s.uid=b.within_recording
    LEFT JOIN LATERAL (SELECT id FROM radio.event WHERE recording_id=s.id
        AND uid=left(b.previous,32)::uuid AND event_key=b.previous
        AND kind='call' AND protocol_id=e.protocol_id OFFSET 0) p ON true
    WHERE b.value='"start"' OR p.id IS NOT NULL ORDER BY b.priority"""


@dataclass
class Membership:
    """A query fragment and the corresponding edited panel details for this snapshot."""

    relation: str
    decisions: dict[int, Any] = field(default_factory=dict)
    groups: dict[int, dict[str, Any]] = field(default_factory=dict)


async def overlay(conn: AsyncConnection, automatic: str) -> Membership:
    """Return a membership relation and guarded values for the panel in this snapshot.

    Read only the automatic groups touched by decisions. Replay in history order, keeping
    copies with their transmission. A join names its two calls, not neighbours by ordinal.
    """
    if not await refresh.existing(conn, VIEW):
        return Membership(automatic)
    # Even an empty join takes a lock on the event table. Keep ordinary
    # marker counts independent of it until an actual edit needs resolving.
    if not await (
        await conn.execute("SELECT 1 FROM viewer.conversation_boundary LIMIT 1")
    ).fetchone():
        return Membership(automatic)
    decisions = await (await conn.execute(_DECISIONS)).fetchall()
    if not decisions:
        return Membership(automatic)
    ends = {n for call, peer, _ in decisions for n in (call, peer) if n is not None}
    members = await conn.execute(
        f"""WITH touched AS (SELECT * FROM {automatic} WHERE call=ANY(%s)),
        affected AS (SELECT call,conversation,copy_of FROM {automatic}
            WHERE conversation IN (SELECT conversation FROM touched)
            UNION ALL SELECT n,NULL,NULL FROM unnest(%s::bigint[]) n
                WHERE NOT EXISTS(SELECT FROM touched WHERE call=n))
        SELECT a.call,a.conversation,coalesce(a.copy_of,a.call),e.t,
            e.t+coalesce(e.seconds,0)*interval '1 second' FROM affected a
        CROSS JOIN LATERAL (SELECT * FROM radio.event WHERE id=a.call OFFSET 0) e
        JOIN radio.recording r ON r.id=e.recording_id
        ORDER BY e.t,e.event_key,r.uid""".encode(),
        (list(ends), list(ends)),
    )
    groups: dict[int, set[int]] = defaultdict(set)
    labels: dict[str | int, int] = {}
    owner: dict[int, int] = {}
    lead: dict[int, int] = {}
    order: dict[int, int] = {}
    times = {}
    automatic_group = {}
    async for call, group, original, start, end in members:
        times[call] = start, end
        automatic_group[call] = group
        lead[call] = original
        order.setdefault(original, len(order))
        owner[original] = labels.setdefault(group or call, len(labels))
        groups[owner[original]].add(original)
    for call, peer, _ in decisions:
        current = owner[lead[call]]
        if peer is None:
            moved = {n for n in groups[current] if order[n] >= order[lead[call]]}
            groups[current].difference_update(moved)
            destination = len(groups)
        else:
            destination = owner[lead[peer]]
            if current == destination:
                continue
            moved = groups[current]
            groups[current] = set()
        groups[destination].update(moved)
        for n in moved:
            owner[n] = destination
    details: dict[int, dict[str, Any]] = {}
    for call, original in lead.items():
        label = owner[original]
        start, end = times[call]
        if label not in details:
            details[label] = {
                "conversation": f"manual:{label}",
                "version": 0,
                "reason": "Edited by hand",
                "speaker_groups": {},
                "uncertain": False,
                "start": start,
                "end": end,
            }
        else:
            details[label]["end"] = max(end, details[label]["end"])
        # Label numbers are local to the original conversation. Number source
        # groups in playback order across the whole edit, not just the visible page.
        sources = details[label]["speaker_groups"]
        if source := automatic_group[call]:
            sources.setdefault(source, len(sources) + 1)
    # Both arrays are integers computed in this snapshot. No public text enters SQL.
    numbers = ",".join(str(int(n)) for n in lead)
    names = ",".join(str(owner[n]) for n in lead.values())
    relation = f"""(WITH changed AS MATERIALIZED (
        SELECT * FROM unnest(ARRAY[{numbers}]::bigint[],ARRAY[{names}]::bigint[]) x(call,label))
        SELECT m.call,m.conversation,m.ordinal,m.copy_of,m.speaker,m.gap_seconds FROM {automatic} m
        WHERE NOT EXISTS(SELECT FROM changed x WHERE x.call=m.call)
        UNION ALL SELECT x.call,'manual:'||x.label,row_number() OVER w,m.copy_of,m.speaker,
            extract(epoch FROM e.t-lag(e.t+coalesce(e.seconds,0)*interval '1 second') OVER w)::float8
        FROM changed x CROSS JOIN LATERAL (SELECT * FROM radio.event WHERE id=x.call OFFSET 0) e
        JOIN radio.recording r ON r.id=e.recording_id
        LEFT JOIN {automatic} m ON m.call=x.call WINDOW w AS (PARTITION BY x.label ORDER BY e.t,e.event_key,r.uid))"""
    return Membership(
        relation,
        {call: value for call, _, value in decisions},
        {call: details[owner[n]] for call, n in lead.items()},
    )
