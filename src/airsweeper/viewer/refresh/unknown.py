"""Index the loader's clear unknowns and non-empty faint bursts separately, per recording."""

from uuid import UUID

from psycopg import AsyncConnection

from airsweeper.viewer import refresh
from airsweeper.viewer.unknown import CHOICE, STEP

# Use the loader's signature when present, never the local number of a signal_group. Without
# one, require a measured channel and modulation plus rate (nearest hundred) or width (kHz).
# Insufficient evidence leaves a singleton. No two missing values contribute to a match.
_CLEAR = """WITH measured AS (
    SELECT r.uid recording,e.event_key key,e.t,nullif(trim(g.label),'') label,
        CASE WHEN e.freq_hz>0 THEN e.freq_hz END freq_hz,
        CASE WHEN e.bandwidth_hz>0 AND e.bandwidth_hz<'Infinity' THEN e.bandwidth_hz END bandwidth_hz,
        CASE WHEN e.seconds>0 AND e.seconds<'Infinity' THEN e.seconds END seconds,
        CASE WHEN abs(e.snr_db)<'Infinity' THEN e.snr_db END snr_db,
        CASE WHEN lower(trim(s.modulation)) NOT IN ('','unknown') THEN trim(s.modulation) END modulation,
        CASE WHEN s.symbol_rate>0 AND s.symbol_rate<'Infinity' THEN s.symbol_rate END symbol_rate,
        CASE WHEN s.deviation_hz>0 AND s.deviation_hz<'Infinity' THEN s.deviation_hz END deviation_hz,
        CASE WHEN s.repeat_seconds>0 AND s.repeat_seconds<'Infinity' THEN s.repeat_seconds END repeat_seconds
    FROM radio.recording r JOIN radio.event e ON e.recording_id=r.id
    JOIN radio.protocol p ON p.id=e.protocol_id
    JOIN radio.signal_shape s ON s.event_id=e.id AND s.evidence IN ('structured','strong')
    LEFT JOIN radio.signal_group g ON g.id=s.group_id
    WHERE r.uid=%s AND e.kind='signal' AND p.name='unknown')
INSERT INTO viewer_derived.unknown_signal
SELECT recording,key,t,md5(CASE
    WHEN label IS NOT NULL THEN 'shape:'||label
    WHEN freq_hz IS NOT NULL AND modulation IS NOT NULL AND coalesce(symbol_rate,bandwidth_hz) IS NOT NULL
    THEN concat_ws(':','channel',freq_hz,lower(modulation),coalesce('rate'||round(symbol_rate/100),
        'width'||round(bandwidth_hz/1000)))
    ELSE concat_ws(':','single',recording,key) END)::uuid,
    freq_hz,bandwidth_hz,seconds,snr_db,modulation,symbol_rate,deviation_hz,repeat_seconds
FROM measured"""

_FAINT = """INSERT INTO viewer_derived.unknown_signal
SELECT r.uid,b.uid::text,b.t,NULL,CASE WHEN b.freq_hz>0 THEN b.freq_hz END,
    CASE WHEN b.bandwidth_hz>0 AND b.bandwidth_hz<'Infinity' THEN b.bandwidth_hz END,
    CASE WHEN b.seconds>0 AND b.seconds<'Infinity' THEN b.seconds END,
    CASE WHEN abs(b.snr_db)<'Infinity' THEN b.snr_db END,
    CASE WHEN lower(trim(m.name)) NOT IN ('','unknown') THEN trim(m.name) END,NULL,
    CASE WHEN b.deviation_hz>0 AND b.deviation_hz<'Infinity' THEN b.deviation_hz END,NULL
FROM radio.recording r JOIN radio.burst b ON b.recording_id=r.id
LEFT JOIN radio.modulation m ON m.id=b.modulation_id WHERE r.uid=%s AND NOT b.empty"""


@refresh.step(STEP)
async def rebuild(conn: AsyncConnection, recording: UUID) -> None:
    """Remember both sides of a move, except on the first pass when there is no baseline."""
    args = (recording,)
    previous = await (
        await conn.execute(
            "SELECT FROM viewer_derived.loaded WHERE recording=%s AND step=%s AND stamp IS NOT NULL",
            (recording, STEP),
        )
    ).fetchone()
    await conn.execute("DELETE FROM viewer_derived.unknown_move WHERE recording=%s", args)
    if previous is not None:
        await conn.execute(
            f"""INSERT INTO viewer_derived.unknown_move
            SELECT recording,key,t,coalesce({CHOICE},family),false FROM viewer_derived.unknown_signal u
            WHERE recording=%s AND family IS NOT NULL""",
            args,
        )
    await conn.execute("DELETE FROM viewer_derived.unknown_signal WHERE recording=%s", args)
    await conn.execute(_CLEAR, args)
    if await refresh.existing(conn, "radio.burst"):
        await conn.execute(_FAINT, args)
    if previous is not None:
        await conn.execute(
            f"""INSERT INTO viewer_derived.unknown_move
            SELECT recording,key,t,coalesce({CHOICE},family),true FROM viewer_derived.unknown_signal u
            WHERE recording=%s AND family IS NOT NULL""",
            args,
        )
        await conn.execute(
            """DELETE FROM viewer_derived.unknown_move a USING viewer_derived.unknown_move b
            WHERE a.recording=%s AND a.recording=b.recording AND a.key=b.key
            AND a.family=b.family AND a.joined<>b.joined""",
            args,
        )
