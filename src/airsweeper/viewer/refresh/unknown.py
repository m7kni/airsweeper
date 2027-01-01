"""Index clear unknowns per recording. The faint list reads the loader's bursts directly."""

from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from airsweeper.harvest.copies import CARRIER, SHARE
from airsweeper.viewer import refresh
from airsweeper.viewer.refresh import explained
from airsweeper.viewer.unknown import CHOICE, STEP

# Use the loader's signature when present, never the local number of a signal_group. Without
# one, require a measured channel and modulation plus rate (nearest hundred) or width (kHz).
# Insufficient evidence leaves a singleton. No two missing values contribute to a match.
# Keep the kind filter outside the recording lookup. Otherwise PostgreSQL can read
# the entire signal time index for every recording, including those with no signals.
_CLEAR = f"""WITH measured AS (
    SELECT r.uid recording,e.event_key key,e.t,nullif(trim(g.label),'') label,
        {explained.UNKNOWN_START} onset,r.centre_hz,
        s.evidence='structured' pattern,
        CASE WHEN e.freq_hz>0 THEN e.freq_hz END freq_hz,
        CASE WHEN e.bandwidth_hz>0 AND e.bandwidth_hz<'Infinity' THEN e.bandwidth_hz END bandwidth_hz,
        CASE WHEN e.seconds>0 AND e.seconds<'Infinity' THEN e.seconds END seconds,
        CASE WHEN abs(e.snr_db)<'Infinity' THEN e.snr_db END snr_db,
        CASE WHEN lower(trim(s.modulation)) NOT IN ('','unknown') THEN trim(s.modulation) END modulation,
        CASE WHEN s.symbol_rate>0 AND s.symbol_rate<'Infinity' THEN s.symbol_rate END symbol_rate,
        CASE WHEN s.deviation_hz>0 AND s.deviation_hz<'Infinity' THEN s.deviation_hz END deviation_hz,
        CASE WHEN s.occupied_hz>0 AND s.occupied_hz<'Infinity' THEN s.occupied_hz END occupied_hz,
        CASE WHEN s.line_hz>0 AND s.line_hz<'Infinity' THEN s.line_hz END line_hz,
        CASE WHEN s.repeat_seconds>0 AND s.repeat_seconds<'Infinity' THEN s.repeat_seconds END repeat_seconds
    FROM radio.recording r CROSS JOIN LATERAL (SELECT * FROM radio.event
        WHERE recording_id=r.id OFFSET 0) e
    JOIN radio.protocol p ON p.id=e.protocol_id
    CROSS JOIN LATERAL (SELECT * FROM radio.signal_shape
        WHERE event_id=e.id AND evidence IN ('structured','strong') OFFSET 0) s
    LEFT JOIN radio.signal_group g ON g.id=s.group_id
    WHERE r.uid=%s AND e.kind='signal' AND p.name='unknown')
SELECT recording,key,t,md5(CASE
    WHEN label IS NOT NULL THEN 'shape:'||label
    WHEN freq_hz IS NOT NULL AND modulation IS NOT NULL AND coalesce(symbol_rate,bandwidth_hz) IS NOT NULL
    THEN concat_ws(':','channel',freq_hz,lower(modulation),coalesce('rate'||round(symbol_rate/100),
        'width'||round(bandwidth_hz/1000)))
    ELSE concat_ws(':','single',recording,key) END)::uuid family,
    freq_hz,bandwidth_hz,seconds,snr_db,modulation,symbol_rate,deviation_hz,repeat_seconds,pattern,
    occupied_hz,line_hz,
    CASE WHEN label IS NULL THEN ''
        WHEN label ~ '^[0-9]+:[0-9]+:[0-9]+$' AND split_part(label,':',1)=freq_hz::text
        THEN split_part(label,':',3) END levels,onset,centre_hz
FROM measured ORDER BY t,freq_hz,key"""


def _same(a: dict, b: dict) -> bool:
    """A later tuning must share measured shape and enough of the earlier burst."""
    if abs(a["freq_hz"] - b["freq_hz"]) >= CARRIER:
        return False
    shared = min(a["seconds"] - (b["t"] - a["t"]).total_seconds(), b["seconds"])
    if shared < SHARE * min(a["seconds"], b["seconds"]):
        return False
    for name, factor in (
        ("bandwidth_hz", 1.5),
        ("deviation_hz", 1.5),
        ("repeat_seconds", 1.2),
        ("symbol_rate", 1.1),
    ):
        x, y = a[name], b[name]
        if x and y and max(x, y) > factor * min(x, y):
            return False
    return any(a[name] and b[name] for name in ("bandwidth_hz", "symbol_rate"))


def _tunings(rows: list[dict], keep: set[UUID]) -> None:
    # Harvest labels of the form centre:width:levels include the tuning itself.
    # Compare only active bursts in the same and adjacent frequency bins.
    active: dict[tuple, list[dict]] = {}
    matches: dict[str, list[dict]] = {}
    for row in rows:
        levels = row.pop("levels")
        hz = row["freq_hz"]
        if levels is None or not hz or not row["seconds"] or not row["modulation"]:
            continue
        shape = row["modulation"].casefold(), levels
        band = hz // CARRIER
        for step in range(band - 1, band + 2):
            key = shape, step
            active[key] = [
                a for a in active.get(key, []) if (row["t"] - a["t"]).total_seconds() < a["seconds"]
            ]
            for a in active[key]:
                if a["family"] != row["family"] and _same(a, row):
                    matches.setdefault(row["key"], []).append(a)
                    matches.setdefault(a["key"], []).append(row)
        active[shape, band].append(row)

    # Prefer named and hand-selected destinations, then the lowest tuning, whichever
    # started first. Only original readings attract matches, so chains stop at one hop.
    anchors = set()
    for row in sorted(rows, key=lambda r: (r["family"] not in keep, r["freq_hz"] or 0)):
        nearby = [a for a in matches.get(row["key"], []) if a["key"] in anchors]
        if nearby and row["family"] not in keep:
            row["family"] = min(nearby, key=lambda a: abs(row["freq_hz"] - a["freq_hz"]))["family"]
        else:
            anchors.add(row["key"])


async def _clear(conn: AsyncConnection, recording: UUID) -> None:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(_CLEAR.encode(), (recording,))
        rows = await cur.fetchall()
    if not rows:
        return
    pinned = await conn.execute("""SELECT subject::uuid FROM viewer.edit WHERE kind='group_name'
        UNION SELECT (value#>>'{}')::uuid FROM viewer.edit WHERE kind='signal_group'""")
    _tunings(rows, {family async for (family,) in pinned})
    await explained.link(conn, recording, rows)
    async with (
        conn.cursor() as cur,
        cur.copy(
            f"COPY viewer_derived.unknown_signal ({','.join(rows[0])}) FROM STDIN".encode()
        ) as copy,
    ):
        for row in rows:
            await copy.write_row(tuple(row.values()))


@refresh.step(STEP)
async def rebuild(conn: AsyncConnection, recording: UUID) -> None:
    """Remember both sides of a move, except on the first pass when there is no baseline."""
    args = (recording,)
    previous = await (
        await conn.execute(
            "SELECT stamp FROM viewer_derived.loaded WHERE recording=%s AND step=%s",
            (recording, STEP),
        )
    ).fetchone()
    # A clip load only changes explanations. Preserve the last real membership
    # changes, just as when a migration clears the stamp to rebuild the groups.
    if previous and previous[0] and previous[0] == await refresh._stamp(conn, recording):
        previous = (None,)
    if previous != (None,):
        await conn.execute("DELETE FROM viewer_derived.unknown_move WHERE recording=%s", args)
    baseline = previous is not None and previous[0] is not None
    if baseline:
        await conn.execute(
            f"""INSERT INTO viewer_derived.unknown_move
            SELECT recording,key,t,coalesce({CHOICE},family),false FROM viewer_derived.unknown_signal u
            WHERE recording=%s AND family IS NOT NULL""",
            args,
        )
    await conn.execute("DELETE FROM viewer_derived.unknown_signal WHERE recording=%s", args)
    await _clear(conn, recording)
    if baseline:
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
