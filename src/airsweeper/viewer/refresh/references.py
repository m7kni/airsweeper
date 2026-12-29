"""Move saved receipts with a recording's linked items."""

from typing import LiteralString
from uuid import UUID

from psycopg import AsyncConnection

from airsweeper.viewer.edits import items, store

# A current exact match takes precedence. A historical alias is only useful
# when its linked item is still present in this recording.
_ALIASES = """WITH history AS (
    SELECT DISTINCT ON (key) key,item FROM viewer.known_key
    WHERE recording=%(recording)s AND link IS NOT NULL ORDER BY key,link DESC)
    SELECT h.key,i.key FROM history h JOIN viewer.item i ON i.id=h.item
    JOIN radio.event e ON e.id=i.event AND e.event_key=i.key
        AND e.recording_id=(SELECT id FROM radio.recording WHERE uid=%(recording)s)
    WHERE i.recording=%(recording)s AND h.key<>i.key AND i.state='linked'
        AND NOT EXISTS(SELECT FROM radio.event old WHERE old.recording_id=e.recording_id
            AND old.uid=left(h.key,32)::uuid AND old.event_key=h.key)"""
_MOVED: LiteralString = """moved AS MATERIALIZED (
    SELECT old,key,old||%(recording)s::text AS old_ref,key||%(recording)s::text AS ref
    FROM unnest(%(old)s::text[],%(new)s::text[]) m(old,key))"""

# Every destination is live and every source is absent, so a destination can
# never also be deleted here. Keep direct receipts distinct from peer receipts.
_RECEIPTS: LiteralString = f"""WITH {_MOVED},
    seen AS (DELETE FROM viewer.follow_seen s USING viewer.follow f,moved m
        WHERE s.follow=f.id AND s.recording=%(recording)s AND s.key=m.old RETURNING s.follow,m.key),
    marked AS (INSERT INTO viewer.follow_seen(follow,recording,key)
        SELECT follow,%(recording)s,key FROM seen ON CONFLICT DO NOTHING),
    fired AS (DELETE FROM viewer.alert_key k USING viewer.follow f,moved m
        WHERE k.follow=f.id AND k.ref IN (m.old_ref,'peer:'||m.old_ref)
        RETURNING k.follow,CASE WHEN k.ref=m.old_ref THEN m.ref ELSE 'peer:'||m.ref END AS ref),
    receipts AS (INSERT INTO viewer.alert_key(follow,ref)
        SELECT follow,ref FROM fired ON CONFLICT DO NOTHING),
    calls AS (DELETE FROM viewer.alert_call a USING viewer.follow f,moved m
        WHERE a.follow=f.id AND a.recording=%(recording)s AND a.key=m.old
        RETURNING a.follow,m.key,a.key AS old,jsonb_set(a.item,'{{key}}',to_jsonb(m.key)) AS item,
            a.counted,a.waiting)
    INSERT INTO viewer.alert_call AS a(follow,recording,key,item,counted,waiting)
    SELECT follow,%(recording)s,key,(array_agg(item ORDER BY counted DESC,old))[1],
        bool_or(counted),bool_and(waiting) FROM calls GROUP BY follow,key
    ON CONFLICT(follow,recording,key) DO UPDATE SET
        counted=a.counted OR excluded.counted,waiting=a.waiting AND excluded.waiting"""

_EXAMPLES: LiteralString = f"""WITH {_MOVED}, updated AS (
    SELECT f.id,jsonb_agg(CASE WHEN m.key IS NULL THEN x.item
        ELSE jsonb_set(x.item,'{{key}}',to_jsonb(m.key)) END ORDER BY x.n) AS examples
    FROM viewer.follow f CROSS JOIN LATERAL jsonb_array_elements(f.unread->'items')
        WITH ORDINALITY x(item,n) LEFT JOIN moved m ON m.old=x.item->>'key'
        AND x.item->>'recording'=replace(%(recording)s::text,'-','')
    GROUP BY f.id HAVING bool_or(m.key IS NOT NULL))
    UPDATE viewer.follow f SET unread=f.unread||jsonb_build_object(
        'items',u.examples,'marker',gen_random_uuid()) FROM updated u WHERE f.id=u.id"""


async def relink(conn: AsyncConnection, recording: UUID) -> None:
    """Refresh the recorded places before new matches can consume their receipts."""
    await store.lock(conn)
    rows = await conn.execute("SELECT id FROM viewer.item WHERE recording=%s", (recording,))
    numbers = [number async for (number,) in rows]
    if not numbers:
        return
    # Use the same conservative move rule as notes and tags. Reception choices
    # read this history directly; do not turn a relinked choice into an exact one.
    await items.reconcile(conn, numbers)
    aliases = await (await conn.execute(_ALIASES, {"recording": recording})).fetchall()
    if not aliases:
        return
    params = {
        "recording": recording,
        "old": [old for old, _ in aliases],
        "new": [key for _, key in aliases],
    }
    # The inbox and notifier take these rows first. Do not race a mark or send
    # by putting its old receipt back after either one has committed.
    await conn.execute("SELECT id FROM viewer.follow ORDER BY id FOR UPDATE")
    await conn.execute(_RECEIPTS, params)
    await conn.execute(_EXAMPLES, params)
