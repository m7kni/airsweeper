"""Index evidence for comparing receptions, one changed recording at a time."""

from __future__ import annotations

from typing import LiteralString
from uuid import UUID

from psycopg import AsyncConnection

from airsweeper.viewer import content, refresh
from airsweeper.viewer.refresh import references

STEP = "receptions"

# A call's signature carries a stamp of the documents it used, after the match hash.
# Search rows can see new words first, so their stamp cannot stand in for this one.
# Older word signatures have no suffix and are due on the first transcript check.
_DOCUMENTS: LiteralString = "FROM radio.document d WHERE d.event_id=e.id AND trim(d.text)<>''"
_DOCUMENT_STAMP: LiteralString = "decode(md5(jsonb_object_agg(d.part,d.text_hash)::text),'hex')"

# A matching source alone is not evidence. A call without words needs both a
# source and a measured sound length. Do not compare filenames or hidden bodies.
_INDEX = f"""WITH facts AS MATERIALIZED (
    SELECT r.uid,e.event_key,e.t,e.kind,e.freq_hz,p.name,c.slot,c.colour,
        CASE WHEN c.mp3 IS NOT NULL THEN c.audio_seconds END AS sound,
        (SELECT jsonb_agg(jsonb_build_array(x.role,q.scheme,q.value) ORDER BY x.role,q.scheme,q.value)
            FROM radio.event_party x JOIN radio.party q ON q.id=x.party_id WHERE x.event_id=e.id
            AND x.role IN ('sender','source','device')) AS source,
        (SELECT jsonb_agg(jsonb_build_array(x.role,q.scheme,q.value) ORDER BY x.role,q.scheme,q.value)
            FROM radio.event_party x JOIN radio.party q ON q.id=x.party_id WHERE x.event_id=e.id
            AND x.role IN ('receiver','destination','group')) AS destination,
        d.words,d.stamp,e.raw
    FROM radio.recording r JOIN radio.event e ON e.recording_id=r.id
    JOIN radio.protocol p ON p.id=e.protocol_id LEFT JOIN radio.call c ON c.event_id=e.id
    CROSS JOIN LATERAL (SELECT jsonb_object_agg(d.part,d.text) AS words,
        CASE WHEN e.kind='call' THEN {_DOCUMENT_STAMP} END AS stamp {_DOCUMENTS}) d
    WHERE r.uid=%s AND e.kind IN ('message','call') AND NOT {content.ENCRYPTED}
), evidence AS (
    SELECT *,CASE WHEN words IS NOT NULL THEN 'words'
        WHEN length(raw)>0 THEN 'bytes'
        WHEN sound>0 AND source IS NOT NULL THEN 'sound' END AS reason FROM facts
)
INSERT INTO viewer_derived.reception
SELECT uid,event_key,t,sha256(convert_to(jsonb_build_array(kind,name,freq_hz,slot,colour,source,destination,
    words,CASE WHEN words IS NULL THEN raw END,CASE WHEN reason='sound' THEN sound END)::text,'UTF8'))
    || coalesce(stamp,''::bytea), reason FROM evidence WHERE reason IS NOT NULL"""


async def follow_transcripts(conn: AsyncConnection) -> None:
    """Make the recordings with stale call evidence due, without reloading them."""
    await conn.execute(
        f"""UPDATE viewer_derived.loaded SET stamp=NULL
        WHERE step=%s AND stamp IS NOT NULL AND recording IN (
            SELECT r.uid FROM radio.call c JOIN radio.event e ON e.id=c.event_id
            JOIN radio.recording r ON r.id=e.recording_id
            LEFT JOIN viewer_derived.reception v ON v.recording=r.uid AND v.key=e.event_key
            WHERE e.kind='call' AND e.protocol_id IS NOT NULL AND NOT {content.ENCRYPTED}
                AND (SELECT {_DOCUMENT_STAMP} {_DOCUMENTS}) IS DISTINCT FROM
                    CASE WHEN v.evidence='words' THEN substr(v.signature,33) END)""".encode(),
        (STEP,),
    )


@refresh.step(STEP, depends=("search",))
async def rebuild(conn: AsyncConnection, recording: UUID) -> None:
    """Replace this recording's comparable items and the time it covered on each frequency."""
    await references.relink(conn, recording)
    # Keep the follower's invalidation from being overwritten by an in-flight rebuild.
    await conn.execute(
        "SELECT 1 FROM viewer_derived.loaded WHERE step=%s AND recording=%s FOR UPDATE",
        (STEP, recording),
    )
    await conn.execute("DELETE FROM viewer_derived.reception WHERE recording=%s", (recording,))
    await conn.execute("DELETE FROM viewer_derived.recorded_band WHERE recording=%s", (recording,))
    await conn.execute(
        """INSERT INTO viewer_derived.recorded_band
        SELECT uid,int8range(centre_hz-rate/2,centre_hz+(rate+1::bigint)/2),
            tstzrange(start,start+seconds*interval '1 second')
        FROM radio.recording WHERE uid=%s AND seconds>0 AND rate>0 AND centre_hz IS NOT NULL""",
        (recording,),
    )
    await conn.execute(_INDEX.encode(), (recording,))
