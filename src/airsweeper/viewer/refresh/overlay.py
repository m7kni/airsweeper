"""Group starts for the workbench without copying any decoded content."""

from uuid import UUID

from psycopg import AsyncConnection

from airsweeper.viewer import refresh

STEP = "overlay"
ROWS = 96
# Prefer the recording sample clock, which is also the clock of the spectrum and clips.
AT = "coalesce(e.sample_start/r.rate::float8,extract(epoch FROM e.t-r.start)::float8)"


@refresh.step(STEP)
async def rebuild(conn: AsyncConnection, recording: UUID) -> None:
    await conn.execute("DELETE FROM viewer_derived.overlay WHERE recording=%s", (recording,))
    await conn.execute(
        f"""INSERT INTO viewer_derived.overlay
        SELECT uid,freq_hz,protocol_id,frame,checked,min(at),max(at),max(at+duration),
            max(greatest(0,width::float8)/2),count(*),array_agg(at),array_agg(id)
        FROM (SELECT r.uid,r.seconds,e.id,e.freq_hz,e.protocol_id,e.kind='frame' AS frame,
                e.checked::text AS checked,{AT} AS at,e.seconds AS duration,e.bandwidth_hz AS width
            FROM radio.recording r JOIN radio.event e ON e.recording_id=r.id
            WHERE e.recording_id=(SELECT id FROM radio.recording WHERE uid=%s) AND r.rate>0) starts
        GROUP BY 1,2,3,4,5,floor(at/nullif(seconds,0)*{ROWS})""",
        (recording,),
    )
