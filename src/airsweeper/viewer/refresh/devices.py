"""Device totals and last reports. Keep the same disclosure and ordering as the detail page."""

from typing import LiteralString
from uuid import UUID

from psycopg import AsyncConnection

from airsweeper.viewer import content, refresh

STEP = "devices"
METERS = ("mbus-2400", "mbus-n-b", "wmbus", "wmbus-c", "wmbus-t", "wize-ld1200")
METER = "(p.scheme='wmbus' OR coalesce(k.name=ANY(%(meter_types)s),false))"
# The M-Bus transport header marks protected readings independently of the link check.
SECURED = """coalesce(e.fields#>>'{decoded,security_mode}',
    e.fields->>'security_mode','0') ~ '^[1-9][0-9]*$'"""
REPORT: LiteralString = f"""x.party_id,p.scheme,p.value AS device,e.id AS event_id,e.t,e.event_key AS key,
    r.uid AS recording,e.checked::text AS checked,
    coalesce({content.MARKED},false) OR ({METER} AND {SECURED}) AS encrypted,
    coalesce(e.fields#>>'{{decoded,complete}}',e.fields->>'complete','true')='false' AS incomplete"""
READABLE = "NOT h.encrypted AND h.checked<>'failed' AND NOT h.incomplete"
ONE_READING: LiteralString = f"""SELECT m.name,m.unit,m.value FROM measurement m
    WHERE m.event_id=h.event_id AND m.party_id=h.party_id AND {READABLE} ORDER BY m.name LIMIT 1"""


# Start from this recording's events. OFFSET 0 keeps PostgreSQL from joining the whole
# history of parties or measurements once per recording. A device can appear in both tabs.
def for_recording(uid: LiteralString) -> LiteralString:
    """The worker and the list must count an unrefreshed recording identically."""
    return f"""WITH heard AS MATERIALIZED (
    SELECT {REPORT},{METER} AS meters
    FROM recording r CROSS JOIN LATERAL (SELECT * FROM event
        WHERE recording_id=r.id AND kind IN ('frame','message') OFFSET 0) e
    CROSS JOIN LATERAL (SELECT party_id FROM event_party
        WHERE event_id=e.id AND role='device' OFFSET 0) x
    JOIN party p ON p.id=x.party_id LEFT JOIN protocol k ON k.id=e.protocol_id
    WHERE r.uid={uid}
), heads AS (
    SELECT DISTINCT ON (meters,party_id) *,count(*) OVER (PARTITION BY meters,party_id) AS reports
    FROM heard ORDER BY meters,party_id,t DESC,key DESC
), latest AS (
    SELECT DISTINCT ON (meters,h.party_id,m.name,m.unit) h.*,m.name,m.unit,m.value,
        count(*) OVER (PARTITION BY meters,h.party_id,m.name,m.unit) AS reports
    FROM heard h CROSS JOIN LATERAL (SELECT name,unit,value FROM measurement
        WHERE event_id=h.event_id AND party_id=h.party_id OFFSET 0) m
    WHERE {READABLE} ORDER BY meters,h.party_id,m.name,m.unit,t DESC,key DESC
)
    SELECT recording,meters,scheme,device,false AS measured,reports,t,key,checked,encrypted,incomplete,
        m.name,m.unit,m.value FROM heads h LEFT JOIN LATERAL ({ONE_READING}) m ON true
    UNION ALL
    SELECT recording,meters,scheme,device,true,reports,t,key,checked,encrypted,incomplete,
        name,unit,value FROM latest"""


@refresh.step(STEP)
async def _devices(conn: AsyncConnection, recording: UUID) -> None:
    await conn.execute("DELETE FROM viewer_derived.device_total WHERE recording=%s", (recording,))
    await conn.execute(
        f"INSERT INTO viewer_derived.device_total {for_recording('%(recording)s')}",
        {"recording": recording, "meter_types": list(METERS)},
    )
