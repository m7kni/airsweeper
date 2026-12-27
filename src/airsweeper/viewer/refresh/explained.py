"""Direct time and frequency coincidences, independent of the proposed or edited family."""

from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass
from uuid import UUID

from psycopg import AsyncConnection

from airsweeper.harvest.copies import CARRIER, SHARE

# Keep both centres inside both narrow passbands. A wide search can contain several services.
MAX_WIDTH = 18_000

# Use the recording clock where available, UTC otherwise. Round both spans to microseconds
# before comparing them, since the loader stores durations as single precision.
ONSET = """CASE WHEN e.sample_start IS NOT NULL AND r.rate>0
    THEN round(e.sample_start::float8*1000000/r.rate)::bigint
    ELSE (extract(epoch FROM e.t-r.start)*1000000)::bigint END"""


def _field(name: str) -> str:
    return f"""coalesce(e.fields->>'{name}',e.fields->'decoded'->>'{name}',
        e.fields->'facts'->>'{name}','')"""


_TIMING = _field("timing")
_BASIS = _field("time_basis")
_OBSERVED = f"""{_field("metadata_only")} NOT IN ('true','1')
    AND {_TIMING} IN ('','energy','measurement') AND {_BASIS}=''"""
UNKNOWN_START = f"CASE WHEN {_OBSERVED} THEN {ONSET} END"

# A sync with no recorded length is not a measured interval. In particular, imputing
# entire DMR or MPT bursts also matches unrelated energy on busy control channels.
_CHECKED = f"""SELECT {ONSET},e.freq_hz,e.bandwidth_hz,e.event_key,p.name,
    CASE WHEN {_OBSERVED} THEN e.seconds
         WHEN {_BASIS}='frame' AND {_TIMING}='frame' AND d.name='packet-flex'
              AND p.name='flex' THEN 96.0/1600+1.76
         WHEN {_BASIS}='address' AND {_TIMING}='address' AND p.name='pocsag'
              AND e.fields->'decoded'->>'speed' IN ('512','1200','2400')
              THEN 32.0/(e.fields->'decoded'->>'speed')::integer END,
    {_BASIS}<>''
FROM radio.recording r JOIN radio.event e ON e.recording_id=r.id
JOIN radio.protocol p ON p.id=e.protocol_id JOIN radio.decoder d ON d.id=e.decoder_id
WHERE r.uid=%s AND e.checked='passed' AND e.kind IN ('message','frame')
  AND p.name NOT IN ('unknown','') AND e.freq_hz>0 AND e.bandwidth_hz>0 AND e.bandwidth_hz<=%s
  AND e.seconds>0 AND e.seconds<'Infinity' AND {_field("metadata_only")} NOT IN ('true','1')"""


@dataclass(frozen=True, slots=True, order=True)
class _Span:
    start: int
    hz: int
    width: float
    key: str
    protocol: str
    length: int
    paging: bool


async def link(conn: AsyncConnection, recording: UUID, rows: list[dict]) -> None:
    """Append a single best direct witness to each row before the worker copies it."""
    bands: dict[int, list[_Span]] = defaultdict(list)
    longest = 0
    checked = await conn.execute(_CHECKED.encode(), (recording, MAX_WIDTH))
    async for start, hz, width, key, protocol, seconds, paging in checked:
        if start is None or not seconds or not (length := round(seconds * 1_000_000)):
            continue
        bands[hz // CARRIER].append(_Span(start, hz, width, key, protocol, length, paging))
        longest = max(longest, length)
    for band in bands.values():
        band.sort()

    for row in rows:
        start, centre = row.pop("onset"), row.pop("centre_hz")
        row["checked_key"] = row["checked_protocol"] = None
        hz, width = row["freq_hz"], row["bandwidth_hz"]
        length = round((row["seconds"] or 0) * 1_000_000)
        if start is None or not hz or not width or width > MAX_WIDTH or not length:
            continue
        best = None
        for index in range(hz // CARRIER - 1, hz // CARRIER + 2):
            band = bands.get(index)
            if not band:
                continue
            first = bisect_left(band, start - longest, key=lambda s: s.start)
            for i in range(first, len(band)):
                other = band[i]
                if other.start >= start + length:
                    break
                gap = abs(hz - other.hz)
                if gap >= min(CARRIER, width / 2, other.width / 2):
                    continue
                if centre and (hz - centre) * (other.hz - centre) < 0:
                    continue  # opposite sides could be a mirror image
                shared = min(start + length, other.start + other.length) - max(start, other.start)
                # Like harvest.events._span, use the address word or the verified FLEX
                # phase rather than the decoder's search window. Require a closer fit.
                if shared < (0.8 if other.paging else SHARE) * min(length, other.length):
                    continue
                # A short burst easily lands inside a long FLEX frame by chance.
                if other.paging and other.protocol == "flex" and shared < SHARE * other.length:
                    continue
                rank = gap, -shared, other.key
                if best is None or rank < best:
                    best = rank
                    row["checked_key"], row["checked_protocol"] = other.key, other.protocol
