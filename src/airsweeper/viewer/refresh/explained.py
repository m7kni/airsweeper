"""What explains an unknown signal, independent of the proposed or edited family.

A direct coincidence in time and frequency comes first. Otherwise a transmission beside the
signal may explain it. A line that never stops and fits a clock comes last and names no item.
Only derived rows change, so removing a rule and rebuilding undoes it.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass
from math import ceil
from uuid import UUID

from psycopg import AsyncConnection

from airsweeper.harvest.copies import CARRIER, SHARE
from airsweeper.viewer.refresh import steady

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


@dataclass(frozen=True, slots=True)
class _Beside:
    """Where a transmission of one type leaves energy, from its own centre in Hz."""

    reason: str
    low: int
    high: int
    fill: float  # the least share of the transmission that the signal must last


# The harvest cuts several channels at once, and a strong packet shows in all of them. That energy
# starts and stops with the packet. A pulse train instead leaves short pieces of its upper sideband.
# Offsets belong to the type of signal, never to a place in the spectrum.
_RULES = {
    "si443x": _Beside("packet", -300_000, 300_000, 0.4),
    "paired-fsk": _Beside("packet", -160_000, 160_000, 0.4),
    "manchester-7812": _Beside("packet", -300_000, 300_000, 0.4),
    "lora": _Beside("packet", -400_000, 400_000, 0.4),
    "pulse-12": _Beside("sideband", 3_000, 6_500, 0),
}
# Energy is timed in steps of 5 ms, and a preamble may start before the symbols that a reader needs.
_SLACK = 10_000
_BESIDE = f"""SELECT {ONSET},e.freq_hz,e.event_key,p.name,
    CASE WHEN {_OBSERVED} THEN e.seconds END,octet_length(e.raw),e.fields->'decoded'
FROM radio.recording r JOIN radio.event e ON e.recording_id=r.id
JOIN radio.protocol p ON p.id=e.protocol_id
WHERE r.uid=%s AND p.name=ANY(%s) AND e.freq_hz>0 AND {_field("metadata_only")} NOT IN ('true','1')
  AND (e.checked='passed' AND e.kind IN ('message','frame')
    OR p.name='pulse-12' AND e.kind='signal' AND {_TIMING}='measurement')"""


def _airtime(protocol: str, octets: int | None, decoded: dict) -> float | None:
    """Seconds from the first symbol read to the end of a checked packet, from its own length.

    The harvest stores no length for most frames. The LoRa sum is the time on air in Semtech's
    SX1261/2 data sheet, for an explicit header and the shortest usual preamble, eight symbols. It is
    for results from before the reader measured the length, preamble included.
    """
    try:
        rate = float(decoded["symbol_rate"])
        if protocol == "lora":
            factor, coding = int(decoded["factor"]), int(decoded["coding_rate"].removeprefix("4/"))
            crc = 16 * (decoded.get("payload_crc_present") is not False)
            short = factor < 7
            slow = rate * 0.016 < 1  # low data rate optimisation, as in lora_body.payload
            bits = 8 * int(decoded["payload_bytes"]) + crc - 4 * factor + (20 if short else 28)
            symbols = (
                8
                + (6.25 if short else 4.25)
                + 8
                + ceil(max(bits, 0) / (4 * (factor - 2 * slow))) * coding
            )
        elif protocol == "manchester-7812":
            # The rate counts half bits. The reader keeps the number of octets, never the octets.
            # Lead 32, mark 34, sixteen for each octet and the check, tail up to 7.
            symbols = 73 + 16 * (int(decoded["payload_bytes"]) + 1)
        elif octets and protocol in ("si443x", "paired-fsk"):
            symbols = {"si443x": 32, "paired-fsk": 64}[protocol] + 8 * octets
        else:
            return None
        return symbols / rate
    except AttributeError, KeyError, TypeError, ValueError, ZeroDivisionError:
        return None  # without a length there is nothing to compare


@dataclass(frozen=True, slots=True, order=True)
class _Sent:
    start: int
    hz: int
    key: str
    protocol: str
    length: int


async def _sent(conn: AsyncConnection, recording: UUID) -> list[_Sent]:
    found = await conn.execute(_BESIDE.encode(), (recording, list(_RULES)))
    sent = []
    async for start, hz, key, protocol, seconds, octets, decoded in found:
        seconds = seconds or _airtime(protocol, octets, decoded or {})
        if start is not None and seconds and 0 < seconds < 3600:
            sent.append(_Sent(start, hz, key, protocol, round(seconds * 1_000_000)))
    return sorted(sent)


def _beside(sent: list[_Sent], longest: int, start: int, hz: int, length: int) -> _Sent | None:
    """The nearest transmission that was on the air for the whole of this signal."""
    best = None
    first = bisect_left(sent, start - longest - _SLACK, key=lambda s: s.start)
    last = bisect_right(sent, start + _SLACK, key=lambda s: s.start)
    for other in sent[first:last]:
        rule = _RULES[other.protocol]
        if (
            start + length <= other.start + other.length + _SLACK
            and rule.low <= hz - other.hz <= rule.high
            and length >= rule.fill * other.length
        ):
            rank = abs(hz - other.hz), other.start, other.key
            if best is None or rank < best[0]:
                best = rank, other
    return best and best[1]


# Every checked frequency counts here, whatever its width and whenever it was heard.
_HEARD = """SELECT DISTINCT e.freq_hz FROM radio.recording r JOIN radio.event e ON e.recording_id=r.id
JOIN radio.protocol p ON p.id=e.protocol_id
WHERE r.uid=%s AND e.checked='passed' AND e.freq_hz>0 AND p.name NOT IN ('unknown','')
ORDER BY 1"""


def _carrier(row: dict) -> bool:
    """Only a carrier was measured: no symbols and nothing that repeats."""
    kinds = (row["modulation"] or "").casefold().split(",")
    return "carrier" in kinds and not row["symbol_rate"] and not row["repeat_seconds"]


async def _lines(
    conn: AsyncConnection, recording: UUID, carriers: list[tuple[dict, int, int]]
) -> None:
    if not carriers:
        return
    tuned = await conn.execute(
        "SELECT seconds,centre_hz,rate FROM radio.recording WHERE uid=%s", (recording,)
    )
    [(seconds, centre, rate)] = await tuned.fetchall()
    places = steady.places([(row["freq_hz"], start, n) for row, start, n in carriers], seconds)
    if not (found := steady.lines(places, centre, rate)):
        return
    checked = [hz async for (hz,) in await conn.execute(_HEARD, (recording,))]
    found = {hz: line for hz, line in found.items() if not steady.beside(hz, checked)}
    for row, *_ in carriers:
        if not row["checked_reason"] and (line := found.get(row["freq_hz"])):
            row["checked_reason"], row["checked_clock"] = line


@dataclass(frozen=True, slots=True, order=True)
class _Span:
    start: int
    hz: int
    width: float
    key: str
    protocol: str
    length: int
    paging: bool


def _explain(row: dict, other: _Span | _Sent, reason: str) -> None:
    row["checked_key"], row["checked_protocol"] = other.key, other.protocol
    row["checked_reason"], row["checked_offset_hz"] = reason, row["freq_hz"] - other.hz


async def link(conn: AsyncConnection, recording: UUID, rows: list[dict]) -> None:
    """Append the reason and the single best witness, if any, before the worker copies the rows."""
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
    sent = await _sent(conn, recording)
    longest_sent = max((s.length for s in sent), default=0)

    carriers: list[tuple[dict, int, int]] = []
    for row in rows:
        start, centre = row.pop("onset"), row.pop("centre_hz")
        row |= dict.fromkeys(
            (
                "checked_key",
                "checked_protocol",
                "checked_reason",
                "checked_offset_hz",
                "checked_clock",
            )
        )
        hz, width = row["freq_hz"], row["bandwidth_hz"]
        length = round((row["seconds"] or 0) * 1_000_000)
        if start is None or not hz or not length:
            continue
        if _carrier(row):
            carriers.append((row, start, length))
        if other := _beside(sent, longest_sent, start, hz, length):
            _explain(row, other, _RULES[other.protocol].reason)
        if not width or width > MAX_WIDTH:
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
                    _explain(row, other, "overlap")  # a direct match replaces one beside it
    await _lines(conn, recording, carriers)
