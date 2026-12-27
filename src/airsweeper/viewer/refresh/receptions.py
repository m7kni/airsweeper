"""Index evidence for comparing receptions, one changed recording at a time."""

from __future__ import annotations

from uuid import UUID

from psycopg import AsyncConnection

from airsweeper.viewer import content, refresh

STEP = "receptions"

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
        (SELECT jsonb_object_agg(d.part,d.text) FROM radio.document d
            WHERE d.event_id=e.id AND trim(d.text)<>'') AS words,
        e.raw
    FROM radio.recording r JOIN radio.event e ON e.recording_id=r.id
    JOIN radio.protocol p ON p.id=e.protocol_id LEFT JOIN radio.call c ON c.event_id=e.id
    WHERE r.uid=%s AND e.kind IN ('message','call') AND NOT {content.ENCRYPTED}
), evidence AS (
    SELECT *,CASE WHEN words IS NOT NULL THEN 'words'
        WHEN length(raw)>0 THEN 'bytes'
        WHEN sound>0 AND source IS NOT NULL THEN 'sound' END AS reason FROM facts
)
INSERT INTO viewer_derived.reception
SELECT uid,event_key,t,sha256(convert_to(jsonb_build_array(kind,name,freq_hz,slot,colour,source,destination,
    words,CASE WHEN words IS NULL THEN raw END,CASE WHEN reason='sound' THEN sound END)::text,'UTF8')),
    reason FROM evidence WHERE reason IS NOT NULL"""


@refresh.step(STEP)
async def rebuild(conn: AsyncConnection, recording: UUID) -> None:
    """Replace this recording's comparable items and the time it covered on each frequency."""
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
