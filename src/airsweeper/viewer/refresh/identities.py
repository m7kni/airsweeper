"""What each identity did by hour, each item once, and which others its items name."""

from __future__ import annotations

from typing import LiteralString
from uuid import UUID

from psycopg import AsyncConnection

from airsweeper.viewer import refresh
from airsweeper.viewer.refresh.summaries import _KNOWN

STEP = "identities"

_DECODED: LiteralString = "coalesce(e.fields->'decoded',e.fields)"
# The frame types with which radios exchange a status, as the readers of NXDN, TETRA and DMR write them.
# Other words with "status" in them, such as "site status", are about the network and not about a radio.
_STATUS: LiteralString = """'status','status-inquiry','status-answer','status-response',
        'broadcast-status','status or precoded'"""
# An item is one thing only, so that the parts of a kind add up to it. A decoder says in one of
# several fields that a frame is about registration, and in words of its own. A LoRaWAN device joins.
WHAT: LiteralString = f"""CASE
    WHEN e.kind='message' THEN CASE WHEN EXISTS(SELECT FROM radio.position o WHERE o.event_id=e.id)
        THEN 'text with position' ELSE 'text' END
    WHEN e.kind<>'frame' THEN e.kind::text
    WHEN EXISTS(SELECT FROM radio.position o WHERE o.event_id=e.id) THEN 'position'
    WHEN concat_ws(' ',e.frame_type,{_DECODED}->>'type',{_DECODED}->>'service',{_DECODED}->>'action',
        {_DECODED}->>'application',{_DECODED}->>'message',{_DECODED}->>'message_type')
        ~* 'registration|affiliation|join-request|\\mARS\\M' THEN 'registration'
    WHEN lower(e.frame_type) IN ({_STATUS}) OR lower({_DECODED}->>'service')='status' THEN 'status'
    WHEN EXISTS(SELECT FROM radio.measurement o WHERE o.event_id=e.id) THEN 'reading'
    ELSE 'control' END"""


@refresh.step(STEP)
async def _identities(conn: AsyncConnection, recording: UUID) -> None:
    values = {"recording": recording}
    for table in ("identity_hour", "met_hour"):
        await conn.execute(
            f"DELETE FROM viewer_derived.{table} WHERE recording=%(recording)s".encode(), values
        )
    # OFFSET 0 for the reason that summaries.py gives: the items of the recording come first.
    await conn.execute(
        f"""WITH heard AS MATERIALIZED (SELECT e.id,date_trunc('hour',e.t) AS hour,e.t,
                e.kind::text AS kind,{WHAT} AS what,x.party_id,x.roles
            FROM radio.event e CROSS JOIN LATERAL (SELECT party_id,array_agg(role ORDER BY role) AS roles
                FROM radio.event_party WHERE event_id=e.id GROUP BY party_id OFFSET 0) x
            WHERE e.recording_id=(SELECT id FROM radio.recording WHERE uid=%(recording)s)),
        known AS MATERIALIZED {_KNOWN},
        used AS (INSERT INTO viewer_derived.identity_hour
            SELECT %(recording)s,hour,i.id,roles,kind,what,sum(events),min(first_t),max(last_t)
            FROM (SELECT hour,party_id,roles,kind,what,count(*) AS events,min(t) AS first_t,max(t) AS last_t
                FROM heard GROUP BY 1,2,3,4,5) n JOIN known i USING(party_id) GROUP BY 2,3,4,5,6)
        INSERT INTO viewer_derived.met_hour
        SELECT %(recording)s,hour,a.id,b.id,kind,sum(events),min(first_t),max(last_t)
        FROM (SELECT h.hour,h.party_id AS one,o.party_id AS other,h.kind,count(*) AS events,
                min(h.t) AS first_t,max(h.t) AS last_t
            FROM heard h JOIN heard o ON o.id=h.id AND o.party_id<>h.party_id GROUP BY 1,2,3,4) n
        JOIN known a ON a.party_id=one JOIN known b ON b.party_id=other GROUP BY 2,3,4,5""",
        values,
    )
