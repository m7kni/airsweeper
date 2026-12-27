"""One row for each item that is worth finding by words, with the owner's tags, names, notes
and corrections.

Control frames and unidentified signals have a row only while they carry an edit.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import LiteralString
from uuid import UUID

from psycopg import AsyncConnection

from airsweeper.viewer import jobs, refresh
from airsweeper.viewer.db import Database
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.ids import Identity

STEP = "search"
_EDITS = "edits"  # its row in "refreshed"
BATCH = 20_000  # rows that get a new name in one transaction
Place = tuple[UUID, UUID]  # the recording and the short key of an item

_EDITED: LiteralString = """SELECT e.id FROM viewer.item v JOIN radio.recording r ON r.uid=v.recording
    JOIN radio.event e ON e.recording_id=r.id AND e.uid=left(v.key,32)::uuid AND e.event_key=v.key
    WHERE EXISTS(SELECT FROM viewer.edit d WHERE d.item=v.id)"""
_WORTH: LiteralString = """SELECT e.id FROM radio.recording r JOIN radio.event e ON e.recording_id=r.id
    LEFT JOIN radio.protocol p ON p.id=e.protocol_id
    WHERE (e.kind IN ('message','call') OR e.kind='signal' AND p.name<>'unknown')"""
_HEARD: LiteralString = """(SELECT string_agg(concat(d.part,d.text_hash),',' ORDER BY d.part)
    FROM radio.document d WHERE d.event_id=e.id AND d.part<>'message')"""
_ROWS: LiteralString = """INSERT INTO viewer_derived.search_item(recording,uid,event,t,freq_hz,kind,protocol,
        checked,encrypted,who,text,transcript,identities,names,tags,note,title,place,corrected,heard)
    SELECT r.uid,e.uid,e.id,e.t,e.freq_hz,e.kind::text,coalesce(p.name,''),e.checked::text,e.encrypted,
        coalesce(w.ids,'{}'),(SELECT d.text FROM radio.document d
            WHERE d.event_id=e.id AND d.part='message' AND NOT e.encrypted),
        CASE WHEN NOT e.encrypted THEN {said} END,
        coalesce(w.found,'{}'),coalesce(w.names,'{}'),
        ARRAY(SELECT DISTINCT g.name FROM viewer.item_tag g
            WHERE g.key=e.event_key AND g.recording=r.uid ORDER BY 1),
        (SELECT n.text FROM viewer.note n WHERE n.key=e.event_key AND n.recording=r.uid),
        concat_ws(' ',p.title,p.name,nullif(p.family,p.name)),
        nullif(concat_ws(' ',f.v->>'place',f.v->>'area',f.v->>'station',f.v->>'locator'),''),
        ARRAY(SELECT DISTINCT part#>>'{}' FROM viewer.correction c
            CROSS JOIN LATERAL jsonb_path_query(c.value,'strict $.**') part
            WHERE c.key=e.event_key AND c.recording=r.uid
                AND jsonb_typeof(part) NOT IN ('object','array','null') ORDER BY 1),{heard}
    FROM wanted JOIN radio.event e USING(id) JOIN radio.recording r ON r.id=e.recording_id
    LEFT JOIN radio.protocol p ON p.id=e.protocol_id
    CROSS JOIN LATERAL (SELECT coalesce(e.fields,'{}')||CASE jsonb_typeof(e.fields->'decoded')
        WHEN 'object' THEN e.fields->'decoded' ELSE '{}' END AS v) f
    LEFT JOIN LATERAL (SELECT array_agg(i.id ORDER BY i.id) AS ids,
            array_agg(i.value ORDER BY i.id) AS found,
            array_agg(i.name ORDER BY i.id) FILTER (WHERE i.name IS NOT NULL) AS names
        FROM (SELECT DISTINCT party_id FROM radio.event_party WHERE event_id=e.id) x
        JOIN radio.party q ON q.id=x.party_id
        JOIN viewer_derived.identity i ON i.scheme=q.scheme AND i.value=q.value) w ON true"""
# Only what was said. The loader's joined text also has a heading and the name of each model, and a
# word of those would match every call. A joined text without its models comes from an older load.
_JOINED: LiteralString = r"""(SELECT string_agg(CASE WHEN d.text LIKE 'automatic, may contain mistakes'||chr(10)||'%%'
        THEN regexp_replace(substr(d.text,strpos(d.text,chr(10))+1),'^[^()\n]+ \([^()\n]+\) ','','gn')
        ELSE d.text END,chr(10) ORDER BY d.part)
    FROM radio.document d WHERE d.event_id=e.id AND d.part<>'message')"""
_SAID: LiteralString = f"""coalesce((SELECT string_agg(h.text,chr(10) ORDER BY h.priority,h.model)
    FROM radio.transcript h WHERE h.event_key=e.event_key AND h.state='done'),{_JOINED})"""


async def _insert(conn: AsyncConnection) -> LiteralString:
    """The statement that makes rows. An older search copy has no transcripts by model."""
    by_model = await refresh.existing(conn, "radio.transcript")
    return _ROWS.replace("{heard}", _HEARD).replace("{said}", _SAID if by_model else _JOINED)


@refresh.step(STEP)
async def _recording(conn: AsyncConnection, recording: UUID) -> None:
    await refresh.hold_search(conn)
    if await _restored(conn):
        await edits(conn)  # or the new rows would get names that are no longer there
    await conn.execute("DELETE FROM viewer_derived.search_item WHERE recording=%s", (recording,))
    await conn.execute(
        f"""WITH wanted AS MATERIALIZED ({_WORTH} AND r.uid=%(recording)s
            UNION {_EDITED} AND v.recording=%(recording)s) {await _insert(conn)}""",
        {"recording": recording},
    )


async def _items(conn: AsyncConnection, places: Collection[Place]) -> None:
    """Make the rows of these items again."""
    if not places:
        return
    values = {"recordings": [one for one, _ in places], "uids": [uid for _, uid in places]}
    given: LiteralString = (
        "(SELECT * FROM unnest(%(recordings)s::uuid[],%(uids)s::uuid[]) g(recording,uid)) g"
    )
    await conn.execute(
        f"""DELETE FROM viewer_derived.search_item s USING {given}
        WHERE s.recording=g.recording AND s.uid=g.uid""",
        values,
    )
    await conn.execute(
        f"""WITH wanted AS MATERIALIZED (
            {_WORTH} AND (r.uid,e.uid) IN (SELECT recording,uid FROM {given})
            UNION {_EDITED} AND (r.uid,e.uid) IN (SELECT recording,uid FROM {given})) {await _insert(conn)}""",
        values,
    )
    # A recording that no refresh has read must be known too, or its rows would outlive it.
    await conn.execute(
        """INSERT INTO viewer_derived.loaded(step,recording) SELECT DISTINCT %(step)s,recording
        FROM viewer_derived.search_item WHERE recording=ANY(%(recordings)s)
        ON CONFLICT DO NOTHING""",
        {"step": STEP, **values},
    )


# Identifies the attempts whose items were read. A restore can bring back another one with the same
# number, but not with the same time.
_ATTEMPTS: LiteralString = """(SELECT string_agg(concat_ws('|',a.id,extract(epoch FROM a.at)),',' ORDER BY a.id)
    FROM viewer.attempt a JOIN viewer_derived.attempt_seen USING(id))"""


async def _restored(conn: AsyncConnection) -> bool:
    """Whether the history is not the one that the rows were made from, as after a restore."""
    row = await (
        await conn.execute(
            f"""SELECT s.change>0 AND NOT EXISTS(SELECT FROM viewer.change c
                    JOIN viewer.change_set k ON k.seq=c.change_set
                    WHERE c.id=s.change AND k.id=s.change_set)
                OR {_ATTEMPTS} IS DISTINCT FROM
                    (SELECT stamp FROM viewer_derived.refreshed WHERE step=%s)
            FROM viewer_derived.edits_seen s""",
            (_EDITS,),
        )
    ).fetchone()
    return row == (True,)


async def edits(conn: AsyncConnection) -> None:
    """Bring the rows of items up to date that were edited since the last look.

    Every edit goes through edits/store.py, which writes a change or counts an attempt. Changes
    become visible in order of their numbers. What is new is read once, before the items and names,
    and only that is noted as seen. An edit that commits in between is thus found by the next look.
    """
    restored = await _restored(conn)
    if restored:
        await conn.execute("DELETE FROM viewer_derived.loaded WHERE step=%s", (STEP,))
        await conn.execute("DELETE FROM viewer_derived.attempt_seen")
        await conn.execute("UPDATE viewer_derived.edits_seen SET change=0,change_set=NULL")
        await conn.execute("DELETE FROM viewer_derived.search_item")
    last = await (
        await conn.execute(
            """SELECT change,(SELECT coalesce(max(id),0) FROM viewer.change)
            FROM viewer_derived.edits_seen"""
        )
    ).fetchone()
    assert last
    seen, newest = last
    attempts = await (
        await conn.execute(
            """SELECT a.id,a.changed,a.change_set FROM viewer.attempt a
            LEFT JOIN viewer_derived.attempt_seen s USING(id) WHERE s.changed IS DISTINCT FROM a.changed"""
        )
    ).fetchall()
    # A restored history can be empty, and the names of the old one must still go.
    if newest == seen and not attempts and not restored:
        return
    # An item that moved to another key has rows at both places.
    rows = await conn.execute(
        """WITH fresh AS (SELECT * FROM viewer.change WHERE id>%s OR change_set=ANY(%s))
        SELECT i.recording,left(i.key,32)::uuid FROM fresh f JOIN viewer.item i ON i.id=f.item
        UNION SELECT (v->>'recording')::uuid,left(v->>'key',32)::uuid
        FROM fresh f CROSS JOIN LATERAL (VALUES(f.before),(f.after)) side(v) WHERE f.kind='link'""",
        (seen, [change_set for _, _, change_set in attempts]),
    )
    await _items(conn, await rows.fetchall())
    await _names(conn)
    await conn.execute(
        """INSERT INTO viewer_derived.attempt_seen SELECT * FROM unnest(%s::bigint[],%s::bigint[])
        ON CONFLICT(id) DO UPDATE SET changed=excluded.changed""",
        ([number for number, _, _ in attempts], [changed for _, changed, _ in attempts]),
    )
    await conn.execute(
        f"""INSERT INTO viewer_derived.refreshed(step,stamp,at) VALUES(%s,{_ATTEMPTS},now())
        ON CONFLICT(step) DO UPDATE SET stamp=excluded.stamp,at=excluded.at""",
        (_EDITS,),
    )
    await conn.execute(
        """UPDATE viewer_derived.edits_seen SET change=%(newest)s,change_set=(SELECT k.id
            FROM viewer.change c JOIN viewer.change_set k ON k.seq=c.change_set WHERE c.id=%(newest)s)""",
        {"newest": newest},
    )


async def _names(conn: AsyncConnection) -> None:
    """Copy the owner's names, and note which rows still have to follow."""
    given = {}
    for text, name in await (
        await conn.execute("SELECT identity,name FROM viewer.name ORDER BY at")
    ).fetchall():
        try:
            who = Identity.parse(text)
        except Problem:
            continue
        # The search copy does not know networks yet, so such a name could reach a stranger.
        if not who.network:
            given[who.scheme, who.value] = name
    values = {
        "schemes": [scheme for scheme, _ in given],
        "values": [value for _, value in given],
        "names": list(given.values()),
    }
    await conn.execute(
        """INSERT INTO viewer_derived.identity(scheme,value)
        SELECT * FROM unnest(%(schemes)s::text[],%(values)s::text[]) g(scheme,value)
        WHERE NOT EXISTS(SELECT FROM viewer_derived.identity i
            WHERE i.scheme=g.scheme AND i.value=g.value) ON CONFLICT DO NOTHING""",
        values,
    )
    await conn.execute(
        """UPDATE viewer_derived.identity i SET name=g.name,
            rename_below=(SELECT max(id)+1 FROM viewer_derived.search_item)
        FROM viewer_derived.identity o
        LEFT JOIN unnest(%(schemes)s::text[],%(values)s::text[],%(names)s::text[]) g(scheme,value,name)
            USING(scheme,value)
        WHERE i.id=o.id AND o.name IS DISTINCT FROM g.name""",
        values,
    )


async def rename(conn: AsyncConnection) -> bool:
    """Write one batch of new names, the latest rows first. Return whether there is more to do."""
    row = await (
        await conn.execute(
            """SELECT id,rename_below FROM viewer_derived.identity
            WHERE rename_below IS NOT NULL ORDER BY rename_below DESC,id LIMIT 1"""
        )
    ).fetchone()
    if not row:
        return False
    who, below = row
    done = await (
        await conn.execute(
            """WITH these AS (SELECT id FROM viewer_derived.search_item
                WHERE who @> ARRAY[%(who)s::bigint] AND id<%(below)s ORDER BY id DESC LIMIT %(most)s),
            put AS (UPDATE viewer_derived.search_item s SET names=ARRAY(
                SELECT i.name FROM viewer_derived.identity i
                WHERE i.id=ANY(s.who) AND i.name IS NOT NULL ORDER BY i.id)
                FROM these WHERE s.id=these.id)
            SELECT count(*),min(id) FROM these""",
            {"who": who, "below": below, "most": BATCH},
        )
    ).fetchone()
    assert done
    await conn.execute(
        "UPDATE viewer_derived.identity SET rename_below=%s WHERE id=%s",
        (done[1] if done[0] == BATCH else None, who),
    )
    return True


@jobs.every(1)
async def _follow_edits(db: Database) -> None:
    more = True
    while more:
        async with refresh.writing(db) as conn:
            if not await refresh.ready(conn):
                return
            await refresh.hold_search(conn)
            await edits(conn)  # each time, so that a tag does not wait for all rows of a name
            more = await rename(conn)


async def transcripts(db: Database) -> None:
    """A transcript can arrive, change or go without a new load of its recording."""
    async with db.read(60) as conn:
        if not await refresh.ready(conn):
            return
        rows = await conn.execute(
            f"""SELECT r.uid,e.uid FROM radio.call c JOIN radio.event e ON e.id=c.event_id
            JOIN radio.recording r ON r.id=e.recording_id
            JOIN viewer_derived.search_item s ON s.recording=r.uid AND s.uid=e.uid
            WHERE s.heard IS DISTINCT FROM {_HEARD}"""
        )
        changed = await rows.fetchall()
    # Making a row again reads the item anew, so it does not matter what happened in between.
    for start in range(0, len(changed), 1000):
        async with refresh.writing(db) as conn:
            if await refresh.ready(conn):
                await refresh.hold_search(conn)
                await _items(conn, changed[start : start + 1000])


@jobs.every(60)
async def _follow_transcripts(db: Database) -> None:
    refresh.beside("transcripts", transcripts, db)
