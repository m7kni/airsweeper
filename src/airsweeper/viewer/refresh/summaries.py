"""Channels, what each identity did by hour, and who talks to whom by hour."""

from __future__ import annotations

from typing import LiteralString
from uuid import UUID

from psycopg import AsyncConnection

from airsweeper.viewer import refresh

CHANNELS, PARTIES = "channels", "parties"
_COUNTS: LiteralString = """(SELECT recording_id,date_trunc('hour',t) AS hour,freq_hz,
    coalesce(protocol_id,0) AS protocol_id,kind,encrypted,checked,count(*) AS events,
    min(t) AS first_t,max(t) AS last_t,max(snr_db) AS best_snr_db
    FROM radio.event GROUP BY 1,2,3,4,5,6,7)"""


async def activity(conn: AsyncConnection) -> LiteralString:
    """The loader's counts by recording and hour. A copy made by "listen sync" has to count."""
    if await refresh.readable(conn, "radio.recording_activity"):
        return "radio.recording_activity"
    return _COUNTS


@refresh.whole(CHANNELS)
async def _channels(conn: AsyncConnection) -> None:
    await conn.execute(
        f"""WITH now AS MATERIALIZED (SELECT a.freq_hz,coalesce(p.name,'') AS protocol,
                a.kind::text AS kind,sum(a.events)::bigint AS events,min(a.first_t) AS first_t,
                max(a.last_t) AS last_t,max(a.best_snr_db) AS best_snr_db
            FROM {await activity(conn)} a LEFT JOIN radio.protocol p ON p.id=a.protocol_id
            GROUP BY 1,2,3),
        gone AS (DELETE FROM viewer_derived.channel c WHERE NOT EXISTS(SELECT FROM now n
            WHERE n.freq_hz=c.freq_hz AND n.protocol=c.protocol AND n.kind=c.kind))
        INSERT INTO viewer_derived.channel AS c SELECT * FROM now
        ON CONFLICT(freq_hz,protocol,kind) DO UPDATE SET events=excluded.events,
            first_t=excluded.first_t,last_t=excluded.last_t,best_snr_db=excluded.best_snr_db
        WHERE (c.events,c.first_t,c.last_t,c.best_snr_db) IS DISTINCT FROM
            (excluded.events,excluded.first_t,excluded.last_t,excluded.best_snr_db)"""
    )


_HEARD: LiteralString = """radio.recording r JOIN radio.event e ON e.recording_id=r.id
    JOIN radio.event_party x ON x.event_id=e.id JOIN radio.party p ON p.id=x.party_id
    JOIN viewer_derived.identity i ON i.scheme=p.scheme AND i.value=p.value"""


@refresh.step(PARTIES)
async def _parties(conn: AsyncConnection, recording: UUID) -> None:
    for table in ("party_hour", "pair_hour"):
        await conn.execute(
            f"DELETE FROM viewer_derived.{table} WHERE recording=%s".encode(), (recording,)
        )
    await conn.execute(
        f"""INSERT INTO viewer_derived.party_hour
        SELECT r.uid,date_trunc('hour',e.t),i.id,x.role,e.kind::text,count(*),min(e.t),max(e.t)
        FROM {_HEARD} WHERE r.uid=%s GROUP BY 1,2,3,4,5""",
        (recording,),
    )
    # An item can name several senders or groups, such as a frame that lists the calls of a whole
    # site. It does not say who talks to whom, so it makes no pair. A radio's network address goes
    # with the other network address, not with the group.
    await conn.execute(
        f"""INSERT INTO viewer_derived.pair_hour
        SELECT recording,date_trunc('hour',t),sender,receiver,kind,count(*),min(t),max(t)
        FROM (SELECT r.uid AS recording,e.t,e.kind::text AS kind,
                min(i.id) FILTER (WHERE x.role IN ('sender','source')) AS sender,
                max(i.id) FILTER (WHERE x.role IN ('sender','source')) AS other_sender,
                min(i.id) FILTER (WHERE x.role IN ('group','receiver','destination')) AS receiver,
                max(i.id) FILTER (WHERE x.role IN ('group','receiver','destination')) AS other_receiver
            FROM {_HEARD}
            WHERE r.uid=%s AND x.role IN ('sender','source','group','receiver','destination')
            GROUP BY e.id,r.uid,p.scheme='ip') named
        WHERE sender=other_sender AND receiver=other_receiver AND sender<>receiver
        GROUP BY 1,2,3,4,5""",
        (recording,),
    )
