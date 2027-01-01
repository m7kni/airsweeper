"""What each identity did by hour, each item once, and which others its items name."""

from __future__ import annotations

from typing import LiteralString
from uuid import UUID

from psycopg import AsyncConnection

from airsweeper.viewer import refresh
from airsweeper.viewer.refresh.summaries import PARTIES, people

STEP = PARTIES

# Explicit endpoints take precedence over YSF relay hops in the global matrix.
_STANDARD = (("sender", "source"), ("group", "receiver", "destination"))
_YSF_IDS = (("source_id",), ("destination_id",))
_YSF_HOPS = (("uplink", "uplink_id"), ("downlink", "downlink_id"))
_RAMSES = (("address-0",), ("address-1",))
_YSF_SCHEMES = ("ysf-radio", "ysf-group", "callsign")


def direction_roles(scheme: str) -> tuple[set[str], set[str]]:
    """Roles recognised in the contact list of a single identity."""
    sources, targets = (set(roles) for roles in _STANDARD)
    if scheme in _YSF_SCHEMES:
        sources.update(_YSF_IDS[0], _YSF_HOPS[0])
        targets.update(_YSF_IDS[1], _YSF_HOPS[1])
    if scheme == "ramses2":
        sources.update(_RAMSES[0])
        targets.update(_RAMSES[1])
    return sources, targets


def directed_pairs() -> str:
    """SQL over people(id, identity, scheme, roles), with one unambiguous pair per address family."""

    def listed(values: tuple[str, ...]) -> str:
        return ",".join(f"'{value}'" for value in values)

    def rank(side: int) -> str:
        return f"""CASE WHEN roles && ARRAY[{listed(_STANDARD[side])}] THEN 1
            WHEN scheme IN ({listed(_YSF_SCHEMES)}) AND roles && ARRAY[{listed(_YSF_IDS[side])}] THEN 2
            WHEN scheme='ramses2' AND roles && ARRAY[{listed(_RAMSES[side])}] THEN 2
            WHEN scheme IN ({listed(_YSF_SCHEMES)}) AND roles && ARRAY[{listed(_YSF_HOPS[side])}] THEN 3 END"""

    return f"""directions AS (SELECT id,identity,scheme='ip' AS network_address,
            {rank(0)} AS starts,{rank(1)} AS ends FROM people),
        preferred AS (SELECT *,min(starts) OVER family AS best_start,min(ends) OVER family AS best_end
            FROM directions WINDOW family AS (PARTITION BY id,network_address)),
        named AS (SELECT id,min(identity) FILTER (WHERE starts=best_start) AS sender,
            min(identity) FILTER (WHERE ends=best_end) AS receiver,
            count(*) FILTER (WHERE starts=best_start) AS senders,
            count(*) FILTER (WHERE ends=best_end) AS receivers FROM preferred GROUP BY id,network_address),
        directed AS (SELECT id,sender,receiver FROM named WHERE senders=1 AND receivers=1 AND sender<>receiver)"""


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
        {directed_pairs()}
        -- The role columns can arrive before or after the directed counts.
        -- Attach direction to the event, not the hour: the same pair can change roles.
        INSERT INTO viewer_derived.met_hour
            (recording,hour,identity,other,kind,roles,other_roles,events,first_t,last_t,directed,sent_first,sent_last)
        SELECT %(recording)s,h.hour,h.identity,o.identity,h.kind,h.roles,o.roles,
            count(*),min(h.t),max(h.t),count(d.id),
            min(h.t) FILTER (WHERE d.id IS NOT NULL),max(h.t) FILTER (WHERE d.id IS NOT NULL)
        FROM people h JOIN people o ON o.id=h.id AND o.identity<>h.identity
        LEFT JOIN directed d ON d.id=h.id AND d.sender=h.identity AND d.receiver=o.identity
        GROUP BY 2,3,4,5,6,7""".encode(),
        values,
    )
