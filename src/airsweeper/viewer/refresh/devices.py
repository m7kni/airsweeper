"""Device totals and last reports. Keep the same disclosure and ordering as the detail page."""

from typing import LiteralString
from uuid import UUID

from psycopg import AsyncConnection

from airsweeper.viewer import content, refresh
from airsweeper.viewer.media.hidden import CARRIER
from airsweeper.viewer.refresh.summaries import PARTIES

STEP = "devices-v5"
PREVIOUS = "devices-v4"
# These are stored protocol, scheme and role names, not labels inferred from payloads.
# Some schemes (such as eui64) are shared with traffic that is not device telemetry.
DEVICE_ROLES = """(VALUES
    ('ramses2','ramses2','address-0'),('ramses2','ramses2','address-1'),
    ('zwave','zwave','sender'),('zwave','zwave','receiver'),
    ('knx-rf','knx-individual','sender'),('knx-rf','knx-individual','receiver'),
    ('enocean','enocean','sender'),('sigfox','sigfox','sender'),
    ('zigbee-subghz','eui64','sender'),('zigbee-subghz','802.15.4-short','sender'),
    ('lorawan','lorawan','sender'),('lorawan','lorawan','receiver'),('lorawan','eui64','sender'),
    ('meshtastic','meshtastic','sender'),('lora','meshtastic','sender'),
    ('lora','lorawan','sender'),('lora','lorawan','receiver'),('lora','eui64','sender'),
    ('nav-ident','nav-ident','sender'),('dme','nav-ident','sender'),
    ('ble-adv','ble-addr','sender'),('meshcore','meshcore','sender'),
    ('ieee802154','eui64','sender'),('ieee802154','802.15.4-short','sender'),
    ('dect','dect-rfpi','sender')
) AS roles(protocol,scheme,role)"""
PROTOCOLS = f"SELECT protocol FROM {DEVICE_ROLES}"
EXTRA_DEVICE = f"""EXISTS (SELECT FROM {DEVICE_ROLES}
    WHERE (protocol,scheme)=(k.name,p.scheme) AND role=ANY(x.roles))"""
FRAME = "e.kind IN ('frame','message')"
# Navigation measurements are stored as signal observations, not decoded frames.
_NAVIGATION = "('nav-ident','dme')"
OBSERVATION = f"(e.kind='signal' AND k.name IN {_NAVIGATION})"
LEGACY_DEVICE = f"({FRAME} AND 'device'=ANY(x.roles))"
IS_DEVICE = f"({LEGACY_DEVICE} OR (({FRAME} OR {OBSERVATION}) AND {EXTRA_DEVICE}))"
METERS = ("mbus-2400", "mbus-n-b", "wmbus", "wmbus-c", "wmbus-t", "wize-ld1200")
METER = "(p.scheme='wmbus' OR coalesce(k.name=ANY(%(meter_types)s),false))"
# The M-Bus transport header marks protected readings independently of the link check.
# Decoded default-key, obfuscated or scrambled readings remain visible.
WEAK = """(coalesce(e.fields->>'protection',e.fields#>>'{decoded,protection}','')
        IN ('obfuscated','scrambled')
    OR coalesce(e.fields->>'key_source',e.fields#>>'{decoded,key_source}','')
        IN ('default','published')
    OR coalesce(e.fields->>'default_key',e.fields#>>'{decoded,default_key}','false')='true')"""
SECURED = f"""(coalesce(e.fields#>>'{{decoded,security_mode}}',
    e.fields->>'security_mode','0') ~ '^[1-9][0-9]*$' AND NOT {WEAK})"""
INCOMPLETE = "coalesce(e.fields#>>'{decoded,complete}',e.fields->>'complete','true')='false'"
# Neighbouring tunings of the same frame differ in receiver metadata. Keep the lowest
# tuning, but never combine distinct payloads, checks, instants, devices or recordings.
REPORT: LiteralString = f"""x.party_id,p.scheme,p.value AS device,e.id AS event_id,e.t,e.event_key AS key,
    e.freq_hz,lag(e.freq_hz) OVER (PARTITION BY x.party_id,r.uid,e.t,e.sample_start,
        e.protocol_id,e.checked,e.encrypted,e.raw,
        e.fields-ARRAY['file','frequency_hz','mhz','level_db','snr_db']
        ORDER BY e.freq_hz,e.event_key) AS previous_hz,
    r.uid AS recording,e.checked::text AS checked,
    coalesce({content.MARKED},false) OR ({METER} AND {SECURED}) AS encrypted,
    {INCOMPLETE} AS incomplete"""
READABLE = "NOT h.encrypted AND h.checked<>'failed' AND NOT h.incomplete"
ONE_READING: LiteralString = f"""SELECT m.name,m.unit,m.value FROM measurement m
    WHERE m.event_id=h.event_id AND m.party_id=ANY(h.parties) AND {READABLE} ORDER BY m.name LIMIT 1"""
HEARD: LiteralString = f"""heard AS MATERIALIZED (
    SELECT *,array_agg(party_id) OVER (PARTITION BY event_id,scheme,device ORDER BY party_id
        ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) AS parties
    FROM reports WHERE previous_hz IS NULL OR freq_hz-previous_hz>{CARRIER}
), receptions AS (SELECT * FROM heard WHERE party_id=parties[1])"""
HEADS = """SELECT DISTINCT ON (meters,party_id,recording) *,
        count(*) OVER w AS reports,min(t) OVER w AS first_t
    FROM receptions WINDOW w AS (PARTITION BY meters,party_id,recording)
    ORDER BY meters,party_id,recording,t DESC,key DESC"""


# The party summary counts every role, including devices with no readings. Only
# trust a negative result for the very same load, in the same statement snapshot.
NO_DEVICES = f"""EXISTS (SELECT FROM viewer_derived.loaded p
    WHERE p.recording=s.recording AND p.step='{PARTIES}' AND p.stamp=s.stamp AND p.failed IS NULL)
    AND NOT EXISTS (SELECT FROM viewer_derived.identity_hour h
        JOIN viewer_derived.identity i ON i.id=h.identity WHERE h.recording=s.recording
        AND (h.kind IN ('frame','message') AND 'device'=ANY(h.roles)
            OR h.kind IN ('frame','message','signal') AND EXISTS (SELECT FROM {DEVICE_ROLES}
                WHERE scheme=i.scheme AND role=ANY(h.roles))))"""


# Start from this recording's events. OFFSET 0 keeps PostgreSQL from joining the whole
# history of parties or measurements once per recording. A device can appear in both tabs.
def for_recording(uid: LiteralString, *, legacy: bool = False) -> LiteralString:
    """The worker and the list must count an unrefreshed recording identically."""
    device = LEGACY_DEVICE if legacy else IS_DEVICE
    kinds = "kind IN ('frame','message')"
    if not legacy:
        kinds = f"""({kinds} OR (kind='signal' AND protocol_id IN
            (SELECT id FROM protocol WHERE name IN {_NAVIGATION})))"""
    return f"""WITH reports AS (
    SELECT {REPORT},{METER} AS meters
    FROM recording r CROSS JOIN LATERAL (SELECT * FROM event
        WHERE recording_id=r.id AND {kinds} OFFSET 0) e
    LEFT JOIN protocol k ON k.id=e.protocol_id
    CROSS JOIN LATERAL (SELECT party_id,array_agg(role) AS roles FROM event_party
        WHERE event_id=e.id AND ({FRAME} OR {OBSERVATION}) GROUP BY party_id) x
    JOIN party p ON p.id=x.party_id
    WHERE r.uid={uid} AND {device}
), {HEARD}, heads AS ({HEADS}), latest AS (
    SELECT DISTINCT ON (meters,h.party_id,m.name,m.unit) h.*,m.name,m.unit,m.value,
        count(*) OVER (PARTITION BY meters,h.party_id,m.name,m.unit) AS reports
    FROM heard h CROSS JOIN LATERAL (SELECT name,unit,value FROM measurement
        WHERE event_id=h.event_id AND party_id=h.party_id OFFSET 0) m
    WHERE {READABLE} ORDER BY meters,h.party_id,m.name,m.unit,t DESC,key DESC
)
    SELECT recording,meters,scheme,device,false AS measured,reports,t,key,checked,encrypted,incomplete,
        m.name,m.unit,m.value,freq_hz,first_t FROM heads h LEFT JOIN LATERAL ({ONE_READING}) m ON true
    UNION ALL
    SELECT recording,meters,scheme,device,true,reports,t,key,checked,encrypted,incomplete,
        name,unit,value,freq_hz,NULL FROM latest"""


@refresh.step(STEP, depends=(PARTIES,))
async def _devices(conn: AsyncConnection, recording: UUID) -> None:
    await conn.execute("DELETE FROM viewer_derived.device_total WHERE recording=%s", (recording,))
    await conn.execute(
        "DELETE FROM viewer_derived.loaded WHERE step=%s AND recording=%s", (PREVIOUS, recording)
    )
    if await (
        await conn.execute(
            f"""SELECT 1 FROM ({await refresh._stamps(conn)}) s
            WHERE s.recording=%s AND {NO_DEVICES}""".encode(),
            (recording,),
        )
    ).fetchone():
        return
    await conn.execute(
        f"INSERT INTO viewer_derived.device_total {for_recording('%(recording)s')}",
        {"recording": recording, "meter_types": list(METERS)},
    )


@refresh.whole("retired-devices")
async def _retired(conn: AsyncConnection) -> None:
    """Drop totals of recordings removed just before upgrading the worker."""
    await conn.execute(
        """WITH retired AS (
        DELETE FROM viewer_derived.loaded l WHERE step=%s
        AND NOT EXISTS (SELECT FROM radio.recording r WHERE r.uid=l.recording)
        RETURNING recording)
        DELETE FROM viewer_derived.device_total d USING retired WHERE d.recording=retired.recording""",
        (PREVIOUS,),
    )
