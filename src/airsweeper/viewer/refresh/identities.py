"""What each identity did by hour, each item once, and which others its items name."""

from __future__ import annotations

from typing import LiteralString
from uuid import UUID

from psycopg import AsyncConnection

from airsweeper.viewer import refresh
from airsweeper.viewer.refresh.summaries import PARTIES, people

STEP = PARTIES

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
    # Start at this recording, not every item of each identity. An ambiguous
    # sender or recipient names a meeting but not a direction. Pair network
    # addresses only with other network addresses.
    await conn.execute(
        f"""WITH {people(WHAT)},
        used AS (INSERT INTO viewer_derived.identity_hour
            SELECT %(recording)s,hour,identity,roles,kind,what,count(*),min(t),max(t)
            FROM people GROUP BY 2,3,4,5,6),
        named AS (SELECT id,
                min(identity) FILTER (WHERE roles && ARRAY['sender','source']) AS sender,
                max(identity) FILTER (WHERE roles && ARRAY['sender','source']) AS other_sender,
                min(identity) FILTER (WHERE roles && ARRAY['group','receiver','destination']) AS receiver,
                max(identity) FILTER (WHERE roles && ARRAY['group','receiver','destination']) AS other_receiver
            FROM people GROUP BY id,scheme='ip'),
        directed AS (SELECT id,sender,receiver FROM named
            WHERE sender=other_sender AND receiver=other_receiver AND sender<>receiver)
        -- The role columns can arrive before or after the directed counts.
        -- Attach direction to the event, not the hour: the same pair can change roles.
        INSERT INTO viewer_derived.met_hour
            (recording,hour,identity,other,kind,roles,other_roles,events,first_t,last_t,directed,sent_first,sent_last)
        SELECT %(recording)s,h.hour,h.identity,o.identity,h.kind,h.roles,o.roles,
            count(*),min(h.t),max(h.t),count(d.id),
            min(h.t) FILTER (WHERE d.id IS NOT NULL),max(h.t) FILTER (WHERE d.id IS NOT NULL)
        FROM people h JOIN people o ON o.id=h.id AND o.identity<>h.identity
        LEFT JOIN directed d ON d.id=h.id AND d.sender=h.identity AND d.receiver=o.identity
        GROUP BY 2,3,4,5,6,7""",
        values,
    )
