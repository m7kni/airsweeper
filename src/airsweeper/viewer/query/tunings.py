"""One result per transmission in a recording. The best *matching* tuning holds its own place.

Read a whole set even at a page boundary. So neither the cursor nor the order of the sources
can decide which reading wins. The stored order never depends on edits or on a filter.
"""

from typing import Any
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from airsweeper.viewer import refresh
from airsweeper.viewer.query.match import Match


async def members(conn: AsyncConnection, targets: str, match: Match | None) -> str:
    """The indexed sets, optionally only those containing one of the given events.

    Calls can be regrouped without a load. Read their links live and keep reception choices
    attached to the exact set of public references, just as in receptions.py.
    """
    where = (match.where if match else "") or "TRUE"
    kinds = match.kinds if match else None
    # With an implicit choice of kinds, edits can bring frames back into a word search.
    if match and not match.filter.kinds and (match.edits or match.terms):
        kinds = None
    call_only = ""
    if match and (match.filter.call_visibility or match.kinds == ("call",)):
        kinds = ("call",)
        call_only = "AND kind='call'"
    scope = ""
    calls = "conversation_members"
    if targets:
        scope = f"""AND (recording,best) IN (SELECT recording,best FROM viewer_derived.tuning
            WHERE event IN ({targets}))"""
        # Seek the original and its copies using their separate indexes. A join on
        # coalesce(copy_of,call) alone scans the whole membership table per batch.
        calls = f"""(SELECT DISTINCT conversation,coalesce(copy_of,call) AS original
            FROM conversation_members WHERE call IN ({targets})) wanted
            CROSS JOIN LATERAL (SELECT call,copy_of FROM conversation_members
                WHERE conversation=wanted.conversation AND (call=original OR copy_of=original)
                AND coalesce(copy_of,call)=original OFFSET 0) peers"""
    allowed = ",".join(f"'{kind}'" for kind in kinds) if kinds else ""
    eligible = f"kind IN ({allowed})" if allowed else "TRUE"
    groups = f"SELECT event,recording,uid,best,preference FROM viewer_derived.tuning WHERE {eligible} {scope}"
    if (not kinds or "call" in kinds) and await refresh.existing(
        conn, "radio.conversation_members"
    ):
        groups += f""" UNION ALL SELECT call,NULL,NULL,coalesce(copy_of,call),
            (copy_of IS NOT NULL)::int FROM {calls}"""
    # Read by primary key, never by scanning every event. Row numbers can be reused after a
    # rebuild, so the public keys of a derived row must agree with the current load too.
    return f"""SELECT g.best,g.preference,e.id,e.uid,e.kind::text AS kind,e.event_key AS key,r.uid AS recording,
        e.freq_hz,e.snr_db,e.event_key||r.uid::text AS ref,({where}) AS fits
        FROM ({groups}) g CROSS JOIN LATERAL (SELECT * FROM event WHERE id=g.event {call_only} OFFSET 0) e
        JOIN recording r ON r.id=e.recording_id
        WHERE (g.uid IS NULL OR (g.uid,g.recording)=(e.uid,r.uid))"""


async def readings(conn: AsyncConnection, targets: str, match: Match | None) -> str:
    """Live readings, with the owner's preference or decision to keep a set separate."""
    groups = await members(conn, targets, match)
    return f"""WITH g AS MATERIALIZED ({groups}),
        choices AS (SELECT best,array_agg(ref ORDER BY ref) AS refs FROM g
            WHERE EXISTS(SELECT FROM viewer.reception_choice) GROUP BY best)
        SELECT g.*,coalesce(g.ref=d.preferred,false) AS chosen FROM g
        LEFT JOIN choices c USING(best) LEFT JOIN viewer.reception_choice d ON d.members=c.refs
        WHERE d.members IS NULL OR d.preferred IS NOT NULL"""


async def others(conn: AsyncConnection, match: Match, targets: str = "") -> str:
    """IDs to omit from this result. Apply every condition, including the load marker, first."""
    return f"""SELECT id FROM (SELECT g.id,row_number() OVER (PARTITION BY g.best,g.recording
            ORDER BY g.chosen DESC,g.preference,g.snr_db DESC NULLS LAST,g.uid) AS n
        FROM ({await readings(conn, targets, match)}) g WHERE fits) ranked WHERE n>1"""


async def copies(conn: AsyncConnection, key: str, recording: UUID) -> list[dict[str, Any]]:
    """Other tunings and the edits a reader can open there, even outside the filter."""
    if not await refresh.existing(conn, "viewer_derived.tuning"):
        return []
    target = """SELECT e.id FROM event e JOIN recording r ON r.id=e.recording_id
        WHERE r.uid=%(rec)s AND e.uid=left(%(key)s,32)::uuid AND e.event_key=%(key)s"""
    query = f"""WITH peers AS ({await readings(conn, target, None)})
        SELECT g.key,g.recording,g.freq_hz,g.snr_db,
        ARRAY(SELECT DISTINCT name FROM viewer.item_tag WHERE key=g.key AND recording=g.recording
            ORDER BY name) AS tags,
        EXISTS(SELECT FROM viewer.note WHERE key=g.key AND recording=g.recording) AS note,
        EXISTS(SELECT FROM viewer.favourite WHERE key=g.key AND recording=g.recording) AS favourite
        FROM peers g WHERE g.recording=%(rec)s AND g.key<>%(key)s AND EXISTS(
            SELECT FROM peers a WHERE a.best=g.best AND a.recording=g.recording AND a.key=%(key)s)
        ORDER BY g.chosen DESC,g.preference,g.snr_db DESC NULLS LAST,g.uid"""
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(query.encode(), {"rec": recording, "key": key})
        return [row | {"recording": recording.hex} async for row in cursor]
