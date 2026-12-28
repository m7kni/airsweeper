"""One copy decision for the detail panel, conversation playback and export.

The search copy can be regrouped without reloading a recording. Read its links
live, ahead of any inference. Only the comparable evidence is a worker summary.
"""

from __future__ import annotations

from typing import LiteralString

from psycopg import AsyncConnection

from airsweeper.viewer import content, refresh

# The query supplied by the caller names the event ids it needs, never a whole
# collection. Include the original even when the request names only a copy.
_KNOWN = """SELECT m.call,coalesce(m.copy_of,m.call) AS original FROM conversation_members m
    WHERE m.call IN (SELECT id FROM wanted) AND (m.copy_of IS NOT NULL OR
        EXISTS(SELECT FROM conversation_members x WHERE x.copy_of=m.call))"""
_KNOWN_MEMBERS = """SELECT k.call,m.call AS peer,k.original,'known' AS reason FROM known k
    JOIN conversation_members m ON m.copy_of=k.original OR m.call=k.original"""
_NOT_KNOWN = """AND NOT EXISTS(SELECT FROM conversation_members m
    WHERE m.copy_of=e.id OR (m.call=e.id AND m.copy_of IS NOT NULL))"""

# Permit clock error, not a chain of successively later repeats. Reject a set
# if any member could also match an item outside that set. One reception
# per recording, and overlapping recording windows if both lengths are known.
_LINKS: LiteralString = """WITH wanted(id) AS MATERIALIZED ({targets}),known AS ({known}),
    neighbours AS (
        SELECT w.id AS call,e.id AS peer,b.t,b.recording,b.evidence,b.signature,
            e.snr_db,band.span FROM wanted w JOIN event v ON v.id=w.id
        JOIN recording s ON s.id=v.recording_id
        JOIN viewer_derived.reception a ON a.recording=s.uid AND a.key=v.event_key
        JOIN viewer_derived.reception b ON b.signature=a.signature
            AND b.t BETWEEN a.t-interval '100 ms' AND a.t+interval '100 ms'
        JOIN recording r ON r.uid=b.recording
        JOIN event e ON e.recording_id=r.id AND e.uid=left(b.key,32)::uuid AND e.event_key=b.key
        LEFT JOIN call c ON c.event_id=e.id
        LEFT JOIN viewer_derived.recorded_band band ON band.recording=b.recording
        WHERE NOT EXISTS(SELECT FROM known k WHERE k.call=w.id)
            AND NOT {encrypted} {exclude}),
    candidates AS (
        SELECT call,signature,min(t) AS first_t,max(t) AS last_t,
            (array_agg(peer ORDER BY snr_db DESC NULLS LAST,recording))[1] AS original
        FROM neighbours GROUP BY call,signature HAVING count(*)>1 AND count(*)=count(DISTINCT recording)
            AND bool_or(call=peer) AND max(t)-min(t)<=interval '100 ms'
            AND NOT coalesce(isempty(range_intersect_agg(span)),false)),
    likely AS (
        SELECT * FROM candidates a WHERE NOT EXISTS(SELECT FROM viewer_derived.reception b
            WHERE b.signature=a.signature AND b.t BETWEEN a.first_t-interval '100 ms' AND a.last_t+interval '100 ms'
                AND b.t NOT BETWEEN a.first_t AND a.last_t)),
    pairs AS ({members}
        SELECT n.call,n.peer,l.original,n.evidence AS reason FROM neighbours n JOIN likely l USING(call)),
    identified AS (
        SELECT p.*,e.event_key AS key,r.uid AS recording,r.radio AS receiver,
            e.t,e.freq_hz,e.seconds,e.snr_db,e.level_db,
            e.event_key||r.uid::text AS ref FROM pairs p JOIN event e ON e.id=p.peer
        JOIN recording r ON r.id=e.recording_id),
    grouped AS (
        SELECT call,array_agg(ref ORDER BY ref) AS members FROM identified GROUP BY call)
    SELECT i.*,g.members,d.members IS NOT NULL AS decided,
        d.members IS NOT NULL AND d.preferred IS NULL AS separate,
        CASE WHEN d.members IS NULL THEN i.original=i.peer ELSE i.ref=d.preferred END AS preferred
    FROM identified i JOIN grouped g USING(call) {choice}"""


def choice(members: LiteralString) -> LiteralString:
    """Use the most specific saved decision whose entire set is still present."""
    # The primary key handles exact sets. Look for an inherited decision only
    # in groups large enough to contain a smaller saved set (at least two).
    return f"""LEFT JOIN LATERAL (
        WITH exact AS (SELECT members,preferred FROM viewer.reception_choice WHERE members={members})
        SELECT * FROM exact UNION ALL (
            SELECT members,preferred FROM viewer.reception_choice
            WHERE cardinality({members})>2 AND NOT EXISTS(SELECT FROM exact) AND members <@ {members}
            ORDER BY cardinality(members) DESC,members LIMIT 1)) d ON true"""


async def links(conn: AsyncConnection, targets: str) -> str:
    """SQL returning each requested call or message and its peers, including itself."""
    grouped = bool(await refresh.existing(conn, "radio.conversation_members"))
    return _LINKS.format(
        targets=targets,
        known=_KNOWN if grouped else "SELECT NULL::bigint AS call WHERE false",
        members=_KNOWN_MEMBERS + " UNION ALL " if grouped else "",
        exclude=_NOT_KNOWN if grouped else "",
        encrypted=content.ENCRYPTED,
        choice=choice("g.members"),
    )


async def available(conn: AsyncConnection) -> bool:
    """The viewer can also open a search copy without either of its own schemas."""
    tables = ("viewer.reception_choice", "viewer_derived.reception")
    return len(await refresh.existing(conn, *tables)) == len(tables)


async def playback(conn: AsyncConnection) -> str:
    """Members of this conversation with playback choices, without regrouping any call."""
    original = "SELECT * FROM conversation_members WHERE conversation=%(conversation)s"
    if not await available(conn):
        return original
    matches = await links(conn, "SELECT call FROM ordered")
    return f"""WITH ordered AS MATERIALIZED ({original}),copies AS ({matches})
        SELECT m.call,m.speaker,m.gap_seconds,m.ordinal,
            CASE WHEN x.separate OR x.peer=m.call THEN NULL ELSE coalesce(x.peer,m.copy_of) END AS copy_of
        FROM ordered m LEFT JOIN copies x ON x.call=m.call AND
            ((x.separate AND x.peer=m.call) OR (x.preferred AND x.peer IN (SELECT call FROM ordered)))"""


async def exported(conn: AsyncConnection) -> str:
    """A compact list of public references per exported item, including the preferred one."""
    matches = await links(conn, "SELECT DISTINCT id FROM here WHERE id IS NOT NULL")
    return f"""SELECT call,jsonb_agg(jsonb_build_object('key',key,'recording',replace(recording::text,'-',''),
        'preferred',preferred,'match',CASE WHEN decided THEN 'chosen' WHEN reason='known' THEN 'known'
        ELSE 'likely' END) ORDER BY ref) AS items FROM ({matches}) links WHERE NOT separate GROUP BY call"""
