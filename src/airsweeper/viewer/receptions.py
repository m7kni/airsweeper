"""One copy decision for the detail panel, conversation playback and export.

The search copy can be regrouped without reloading a recording. Read its links
live, ahead of any inference. Only the comparable evidence is a worker summary.
"""

from __future__ import annotations

from psycopg import AsyncConnection

from airsweeper.viewer import content, refresh

# The query supplied by the caller names the event ids it needs, never a whole
# collection. Include the original even when the request names only a copy.
_KNOWN = """SELECT m.call,coalesce(m.copy_of,m.call) AS original FROM conversation_members m
    WHERE m.call IN (SELECT id FROM wanted) AND (m.copy_of IS NOT NULL OR
        m.call IN (SELECT copy_of FROM conversation_members WHERE copy_of IS NOT NULL))"""
# Two equality joins let a busy follow hash the members once. An OR here
# makes it scan every conversation member for every matched copy.
_KNOWN_MEMBERS = """SELECT k.call,m.call AS peer,k.original,'known' AS reason FROM {units} k
    JOIN conversation_members m ON m.call=k.original
    UNION ALL SELECT k.call,m.call,k.original,'known' FROM {units} k
    JOIN conversation_members m ON m.copy_of=k.original AND m.call<>k.original"""
# Keep the two anti-joins hashable even when the alert has materialised
# membership for the relevant conversations and there are no indexes on it.
_NOT_KNOWN = """AND NOT EXISTS(SELECT FROM conversation_members m WHERE m.copy_of=e.id)
    AND NOT EXISTS(SELECT FROM conversation_members m WHERE m.call=e.id AND m.copy_of IS NOT NULL)"""

# A live reference wins over history. Otherwise follow the edit store's active
# link, but do not let two saved members collapse to the same current item.
_LATEST = """LATERAL (
        SELECT i.key,i.recording,i.state FROM viewer.known_key k JOIN viewer.item i ON i.id=k.item
        WHERE k.key=left(s.ref,-36) AND k.recording=right(s.ref,36)::uuid
        ORDER BY k.link IS NOT NULL,k.link DESC LIMIT 1
    ) moved ON"""
# Across an archive, resolve the winning link once per saved reference without
# rebuilding a join to the whole item table inside each lateral lookup.
_ARCHIVE_LATEST = """(SELECT DISTINCT ON (s.ref) s.ref,i.key,i.recording,i.state
    FROM saved_refs s JOIN viewer.known_key k ON k.key=left(s.ref,-36) AND k.recording=right(s.ref,36)::uuid
    JOIN viewer.item i ON i.id=k.item ORDER BY s.ref,k.link IS NOT NULL,k.link DESC
    ) moved ON moved.ref=s.ref AND"""
_CHOICES = """saved_refs AS (SELECT DISTINCT unnest(members) AS ref FROM viewer.reception_choice),
    current_refs AS (
        SELECT s.ref,coalesce(moved.key||moved.recording::text,s.ref) AS current
        FROM saved_refs s LEFT JOIN {latest} moved.state='linked' AND moved.key<>left(s.ref,-36) AND NOT EXISTS(
            SELECT FROM recording r CROSS JOIN LATERAL (SELECT FROM event WHERE recording_id=r.id
                AND uid=left(s.ref,32)::uuid AND event_key=left(s.ref,-36) OFFSET 0) e
            WHERE r.uid=moved.recording)),
    resolved AS MATERIALIZED (
        SELECT d.members AS stored,array_agg(a.current ORDER BY a.current) AS members,
            max(a.current) FILTER(WHERE a.ref=d.preferred) AS preferred
        FROM viewer.reception_choice d CROSS JOIN LATERAL unnest(d.members) saved(ref)
        JOIN current_refs a ON a.ref=saved.ref GROUP BY d.members
        HAVING count(DISTINCT a.current)=cardinality(d.members))"""

BANDS = """SELECT uid,radio,int8range(centre_hz-rate/2,centre_hz+(rate+1::bigint)/2) AS band,
    tstzrange(start,start+seconds*interval '1 second') AS span
    FROM radio.recording WHERE seconds>0 AND rate>0 AND centre_hz IS NOT NULL"""


# Permit clock error, not a chain of successively later repeats. Reject a set
# if any member could also match an item outside that set. One reception
# per recording, and overlapping recording windows if both lengths are known.
_LINKS = """WITH wanted(id) AS MATERIALIZED ({targets}),known AS ({known}),
    {leaders}
    nearby AS {batch} (
        SELECT w.id AS call,b.key,b.t,b.recording,b.evidence,b.signature
        FROM wanted w {resolve}
        -- Start with each requested key, never join every possible pair to
        -- every target. Single recordings cannot pass the distinct test.
        CROSS JOIN LATERAL (SELECT a.signature,a.t FROM viewer_derived.reception a
            WHERE a.recording={recording} AND a.key={key} AND EXISTS (
                SELECT FROM viewer_derived.reception other WHERE other.signature=a.signature
                AND other.t BETWEEN a.t-interval '100 ms' AND a.t+interval '100 ms'
                AND other.recording<>a.recording OFFSET 0) OFFSET 0) a
        CROSS JOIN LATERAL (SELECT * FROM viewer_derived.reception b WHERE b.signature=a.signature
            AND b.t BETWEEN a.t-interval '100 ms' AND a.t+interval '100 ms' OFFSET 0) b
        WHERE NOT EXISTS(SELECT FROM known k WHERE k.call=w.id)),
    received AS {batch} (
        SELECT b.call,e.id,b.t,b.recording,b.evidence,b.signature,e.encrypted,e.fields,
            e.protocol_id,e.snr_db,CASE WHEN r.seconds>0 AND r.rate>0 AND r.centre_hz IS NOT NULL
                THEN tstzrange(r.start,r.start+r.seconds*interval '1 second') END AS span
        FROM nearby b JOIN recording r ON r.uid=b.recording
        CROSS JOIN LATERAL (SELECT * FROM event WHERE recording_id=r.id
            AND uid=left(b.key,32)::uuid AND event_key=b.key OFFSET 0) e),
    neighbours AS (
        SELECT e.call,e.id AS peer,e.t,e.recording,e.evidence,e.signature,e.snr_db,e.span
        FROM received e LEFT JOIN call c ON c.event_id=e.id
        WHERE NOT {encrypted} {exclude}),
    candidates AS (
        SELECT call,signature,min(t) AS first_t,max(t) AS last_t,
            (array_agg(peer ORDER BY snr_db DESC NULLS LAST,recording))[1] AS original
        FROM neighbours GROUP BY call,signature HAVING count(*)>1 AND count(*)=count(DISTINCT recording)
            AND bool_or(call=peer) AND max(t)-min(t)<=interval '100 ms'
            AND NOT coalesce(isempty(range_intersect_agg(span)),false)),
    -- A broad follow can look like one row to the planner. Group once,
    -- not once per neighbour in a nested loop back to the same set.
    likely AS MATERIALIZED (
        SELECT * FROM candidates a WHERE NOT EXISTS(SELECT FROM viewer_derived.reception b
            WHERE b.signature=a.signature AND b.t BETWEEN a.first_t-interval '100 ms' AND a.last_t+interval '100 ms'
                AND b.t NOT BETWEEN a.first_t AND a.last_t OFFSET 0)),
    pairs AS ({members}
        SELECT n.call,n.peer,l.original,n.evidence AS reason FROM neighbours n JOIN likely l USING(call)),
    peers AS {batch} (
        SELECT p.*,e.event_key AS key,e.recording_id,e.t,e.freq_hz,e.seconds,e.snr_db,e.level_db
        FROM pairs p CROSS JOIN LATERAL (SELECT * FROM event WHERE id=p.peer OFFSET 0) e),
    identified AS (
        SELECT p.call,p.peer,p.original,p.reason,p.key,r.uid AS recording,r.radio AS receiver,
            p.t,p.freq_hz,p.seconds,p.snr_db,p.level_db,p.key||r.uid::text AS ref
        FROM peers p JOIN recording r ON r.id=p.recording_id),
    grouped AS (
        SELECT call,array_agg(ref ORDER BY ref) AS members FROM identified GROUP BY call),
    {choices}
    {result}"""

_RESULT = """SELECT i.*,g.members,d.previous,coalesce(d.matches=1,false) AS decided,
        coalesce(d.matches=1 AND d.preferred IS NULL,false) AS separate,
        CASE WHEN d.matches=1 THEN i.ref=d.preferred ELSE i.original=i.peer END AS preferred
    FROM grouped g LEFT JOIN LATERAL (
        SELECT d.preferred,count(*) OVER (PARTITION BY d.stored=g.members,d.members=g.members) AS matches,
            jsonb_agg(to_jsonb(d.stored)) OVER () AS previous
        FROM resolved d WHERE d.members <@ g.members AND (d.preferred IS NOT NULL OR d.members=g.members)
        ORDER BY (d.stored=g.members) DESC,(d.members=g.members) DESC LIMIT 1
    ) d ON true JOIN identified i USING(call)"""

# A subset must contain its first member. Hash on that member before checking
# containment. Repeated peers must not turn one saved decision into a tie.
_ARCHIVE_RESULT = """, decision AS (
    SELECT DISTINCT ON (a.call) a.call,d.preferred,
        count(*) OVER (PARTITION BY a.call,d.stored=a.members,d.members=a.members) AS matches
    FROM (SELECT DISTINCT call,ref FROM identified) p JOIN resolved d ON d.members[1]=p.ref
    JOIN grouped a USING(call)
    WHERE d.members <@ a.members AND (d.preferred IS NOT NULL OR d.members=a.members)
    ORDER BY a.call,(d.stored=a.members) DESC,(d.members=a.members) DESC
    ), copies AS MATERIALIZED (
        SELECT i.call,i.peer,i.ref,coalesce(d.matches=1 AND d.preferred IS NULL,false) AS separate,
            CASE WHEN d.matches=1 THEN i.ref=d.preferred ELSE i.original=i.peer END AS preferred
        FROM identified i LEFT JOIN decision d USING(call))
    SELECT * FROM copies
    UNION ALL SELECT k.call,c.peer,c.ref,c.separate,c.preferred
    FROM known k JOIN leaders l USING(original) JOIN copies c ON c.call=l.call
    WHERE k.call<>l.call AND c.preferred AND NOT c.separate"""

# The archive needs each receipt once, not every (matching call, peer) pair.
# Resolve a known unit under one matching call, then give its other matches
# only the winning peer. Unmatched peers are still present under the leader.
_LEADERS = """leaders AS (SELECT original,min(call) AS call FROM known GROUP BY original),"""


async def links(
    conn: AsyncConnection, targets: str, *, keyed: bool = False, archive: bool = False
) -> str:
    """Return peers, favouring an exact choice over a single inherited preference.

    A decision to keep items separate applies only to the full set. If two
    choices tie after regrouping, leave the default in place until the user picks.
    A keyed target already supplies the event's key and recording beside its id.
    Archive alerts consume only the compact peer receipts and winning links.
    """
    grouped = bool(await refresh.existing(conn, "radio.conversation_members"))
    return _LINKS.format(
        targets=targets,
        # A hash of all calls, recordings or members inside a lateral seek
        # would be rebuilt per peer. Finish each batch before joining it.
        batch="MATERIALIZED" if archive else "NOT MATERIALIZED",
        resolve=""
        if keyed
        else """CROSS JOIN LATERAL (SELECT event_key,recording_id FROM event WHERE id=w.id OFFSET 0) v
        JOIN recording s ON s.id=v.recording_id""",
        recording="w.recording" if keyed else "s.uid",
        key="w.key" if keyed else "v.event_key",
        choices=_CHOICES.format(latest=_ARCHIVE_LATEST if archive else _LATEST),
        result=_ARCHIVE_RESULT if archive else _RESULT,
        leaders=_LEADERS if archive else "",
        known=_KNOWN
        if grouped
        else "SELECT NULL::bigint AS call,NULL::bigint AS original WHERE false",
        members=_KNOWN_MEMBERS.format(units="leaders" if archive else "known") + " UNION ALL "
        if grouped
        else "",
        exclude=_NOT_KNOWN if grouped else "",
        encrypted=content.ENCRYPTED,
    )


async def available(conn: AsyncConnection) -> bool:
    """The viewer can also open a search copy without either of its own schemas."""
    tables = ("viewer.reception_choice", "viewer_derived.reception")
    return len(await refresh.existing(conn, *tables)) == len(tables)


async def playback(conn: AsyncConnection, members: str = "conversation_members") -> str:
    """Members of this conversation with playback choices, without regrouping any call."""
    original = f"SELECT * FROM {members} WHERE conversation=%(conversation)s"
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
