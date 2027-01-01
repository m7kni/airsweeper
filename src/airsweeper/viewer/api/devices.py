"""Read named devices and packet metadata from the search copy, not from the radios or files."""

from __future__ import annotations

import asyncio
import math
from datetime import datetime
from typing import Any, LiteralString

from psycopg import AsyncConnection
from psycopg.errors import QueryCanceled
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.harvest.evidence import LOADER
from airsweeper.packet_protocols import registration
from airsweeper.viewer import content, ids, paging, refresh
from airsweeper.viewer.api.items import _all, _flag, _Item, _placeless
from airsweeper.viewer.api.search import _there
from airsweeper.viewer.api.summary import _name, _public
from airsweeper.viewer.edits import store
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.names import title
from airsweeper.viewer.paging import stamp
from airsweeper.viewer.query.filter import Filter
from airsweeper.viewer.query.walk import Clock
from airsweeper.viewer.refresh import devices as totals

Row = dict[str, Any]
_METERS = totals.METERS
# Include stored results even when this host lacks the optional reader.
_PACKETS = registration()
_MESH = tuple(_PACKETS.device_families["mesh"])
_AMATEUR_PACKET = (
    "packet-300",
    "packet-2400",
    "packet-2400-j",
    "packet-4800",
    "packet-19200",
    "packet-38400",
)
_AX25 = (*_PACKETS.ax25_modes, *_AMATEUR_PACKET)
_PACKET_TYPES = ("aprs", *_PACKETS.packet_types, *_AMATEUR_PACKET, "wmbus-c", "wmbus-t")
_TIME = """(%(start)s::timestamptz IS NULL OR e.t>=%(start)s)
    AND (%(end)s::timestamptz IS NULL OR e.t<%(end)s)"""

# These lists only read frames and messages, not calls with a separate status column.
_MARKED: LiteralString = f"coalesce({content.MARKED},false)"
_SECURED = totals.SECURED
_ONE_READING = totals.ONE_READING

# Sum only gaps within recordings. The time between recordings is not listening time.
_STATS = """sum(reports) OVER w::bigint AS receptions,
    sum(extract(epoch FROM t-first_t)) OVER w/nullif(sum(reports-1) OVER w,0) AS interval_s"""
_AFTER = """(%(after_scheme)s::text IS NULL OR (h.t,h.scheme,h.device)<
    (SELECT t,scheme,device FROM heads WHERE (scheme,device)=(%(after_scheme)s,%(after_device)s)))"""
_ORDER = "ORDER BY h.t DESC,h.scheme DESC,h.device DESC"

# A reader can type "temperature" for temperature_C, including when the unit is °C.
_MATCH = """(%(name)s::text IS NULL OR name=%(name)s OR
    lower(name)=lower(%(name)s||'_'||replace(unit,'°','')))
    AND (%(unit)s::text IS NULL OR unit=%(unit)s)"""


_CURRENT = "WITH counts AS NOT MATERIALIZED (SELECT * FROM viewer_derived.device_total),"
# Only compute the missing totals once. Inline the union so the page and both lateral
# lookups can still use the device index. Withdrawn recordings have no replacement rows.
_DURING = f"""WITH fresh AS MATERIALIZED (
    SELECT d.* FROM unnest(%(changed)s::uuid[]) AS changed(uid)
    CROSS JOIN LATERAL ({totals.for_recording("changed.uid")}) d
), counts AS NOT MATERIALIZED (
    SELECT * FROM viewer_derived.device_total WHERE recording<>ALL(%(changed)s::uuid[])
    UNION ALL SELECT * FROM fresh
),"""
# Rank by reception time even when a filter selects devices by an earlier measurement.
_PAGE = f"""heads AS (
    SELECT scheme,device,max(t) AS t,array_agg(DISTINCT name) FILTER (WHERE measured) AS names,
        array_agg(DISTINCT unit) FILTER (WHERE measured AND unit IS NOT NULL) AS units
    FROM counts
    WHERE meters=%(meters)s GROUP BY scheme,device
    HAVING NOT %(only_matching)s OR bool_or(measured AND {_MATCH})
), page AS (
    SELECT * FROM heads h WHERE {_AFTER} {_ORDER} LIMIT 61
)
SELECT p.scheme,p.device AS value,p.names,p.units,h.receptions,to_jsonb(h) AS last_heard,
    CASE WHEN h.name IS NOT NULL THEN to_jsonb(h) END AS heard_value,
    coalesce(m.n,0) AS readings,to_jsonb(m) AS last_measured
FROM page p CROSS JOIN LATERAL (
    SELECT d.*,{_STATS} FROM counts d
    WHERE meters=%(meters)s AND NOT measured AND (scheme,device)=(p.scheme,p.device)
    WINDOW w AS ()
    ORDER BY t DESC,key DESC,recording DESC LIMIT 1
) h LEFT JOIN LATERAL (
    SELECT d.*,sum(reports) OVER ()::bigint AS n FROM counts d
    WHERE meters=%(meters)s AND measured AND (scheme,device)=(p.scheme,p.device)
        AND {_MATCH}
    ORDER BY t DESC,key DESC,recording DESC,name LIMIT 1
) m ON true {_ORDER}"""


def _reports(indexed: bool) -> str:
    # For a date range, start at devices whose recording spans overlap it. The
    # identity and time index then skips unrelated traffic on the same channel.
    parties = (
        """(SELECT p.* FROM party p JOIN (
        SELECT DISTINCT scheme,device FROM viewer_derived.device_total
        WHERE NOT measured AND meters=%(meters)s
        AND (%(start)s::timestamptz IS NULL OR t>=%(start)s)
        AND (%(end)s::timestamptz IS NULL OR first_t<%(end)s)
    ) d ON p.scheme=d.scheme AND p.value=d.device)"""
        if indexed
        else "party"
    )
    return f"""WITH reports AS (
    SELECT {totals.REPORT},%(meters)s AS meters,r.start AS source_start,r.seconds AS source_seconds
    FROM {parties} p CROSS JOIN LATERAL (SELECT party_id,event_id,array_agg(role) AS roles
        FROM event_party WHERE party_id=p.id
        AND (%(start)s::timestamptz IS NULL OR t>=%(start)s)
        AND (%(end)s::timestamptz IS NULL OR t<%(end)s) GROUP BY party_id,event_id) x
    CROSS JOIN LATERAL (SELECT * FROM event WHERE id=x.event_id OFFSET 0) e
    JOIN recording r ON r.id=e.recording_id
    LEFT JOIN protocol k ON k.id=e.protocol_id
    WHERE {totals.IS_DEVICE} AND %(meters)s={totals.METER}
        AND (%(scheme)s::text IS NULL OR (p.scheme,p.value)=(%(scheme)s,%(device)s))
        AND {_TIME}
), {totals.HEARD}, available AS (
    SELECT h.*,m.name,m.unit,m.value FROM heard h
    CROSS JOIN LATERAL (SELECT name,unit,value FROM measurement
        WHERE event_id=h.event_id AND party_id=h.party_id OFFSET 0) m
    WHERE {totals.READABLE}
), readings AS (
    SELECT * FROM available WHERE {_MATCH}
)"""


# Use the public cursor identity across networks, just as the undated list does.
# The winning row still carries its own party_id for the measurement lookup.
_DEVICE_LIST = f""", heads AS (
    SELECT DISTINCT ON (scheme,device) *,{_STATS} FROM ({totals.HEADS}) shifts
    WINDOW w AS (PARTITION BY scheme,device) ORDER BY scheme,device,t DESC,key DESC,recording DESC
), latest AS (
    SELECT DISTINCT ON (scheme,device) *,count(*) OVER (PARTITION BY scheme,device) AS readings
    FROM readings ORDER BY scheme,device,t DESC,key DESC,recording DESC,name
)
    SELECT h.scheme,h.device AS value,a.names,a.units,h.receptions,to_jsonb(h) AS last_heard,
        to_jsonb(heard_value) AS heard_value,coalesce(m.readings,0) AS readings,to_jsonb(m) AS last_measured
    FROM heads h LEFT JOIN latest m USING(scheme,device)
    LEFT JOIN (SELECT scheme,device,array_agg(DISTINCT name) AS names,
        array_agg(DISTINCT unit) FILTER (WHERE unit IS NOT NULL) AS units FROM available
        GROUP BY scheme,device) a USING(scheme,device)
    LEFT JOIN LATERAL ({_ONE_READING}) heard_value ON true
    WHERE {_AFTER} AND (NOT %(only_matching)s OR m.readings>0)
    {_ORDER} LIMIT 61"""
# Keep short series intact. For long ones send the range and count of each occupied
# interval. Zoom links use the first and last instants, so even the final sample is included.
_SERIES = """, spans AS (
    SELECT readings.*,count(*) OVER w AS total,min(t) OVER w AS start_t,max(t) OVER w AS end_t,
        dense_rank() OVER (ORDER BY name,unit) AS series
    FROM readings WINDOW w AS (PARTITION BY name,unit)
), bins AS (
    SELECT *,CASE WHEN total<=240 THEN row_number() OVER (PARTITION BY series ORDER BY t,key,recording)
        ELSE floor(120*extract(epoch FROM t-start_t)/(extract(epoch FROM end_t-start_t)+0.000001))
        END AS bucket FROM spans WHERE series<=13
)
SELECT DISTINCT ON (series,bucket) bins.*,min(value) OVER w AS low,max(value) OVER w AS high,
    count(*) OVER w AS samples,max(t) OVER w + interval '1 microsecond' AS until
FROM bins WINDOW w AS (PARTITION BY series,bucket)
ORDER BY series,bucket,t,key,recording"""


# Let the planner choose indexed lookups for a narrow range and a set join for a
# broad one. Do not join source recordings or build public keys for the summary.
def _telemetry_readings(channel: bool) -> str:
    restriction = _CHANNEL if channel else _DIRECTORY
    return f"""WITH available AS (
    SELECT k.name AS protocol,e.freq_hz,e.t,e.id AS event_id,m.name,m.unit,m.value
    FROM measurement m JOIN event e ON e.id=m.event_id AND e.t=m.t
    JOIN protocol k ON k.id=e.protocol_id LEFT JOIN call c ON c.event_id=e.id AND e.kind='call'
    WHERE m.party_id IS NULL AND {_TIME} AND e.checked<>'failed' AND NOT ({totals.INCOMPLETE})
        AND NOT ({content.ENCRYPTED}) AND NOT (coalesce(k.name=ANY(%(meter_types)s),false) AND {totals.SECURED})
        AND (%(start)s::timestamptz IS NULL OR m.t>=%(start)s)
        AND (%(end)s::timestamptz IS NULL OR m.t<%(end)s)
        AND {restriction}
), readings AS (SELECT * FROM available WHERE {_MATCH})"""


_CHANNEL = "k.name=%(protocol)s AND e.freq_hz=%(freq_hz)s"
_DIRECTORY = (
    """(%(after_protocol)s::text IS NULL OR (k.name,e.freq_hz)>(%(after_protocol)s,%(after_hz)s))"""
)
_TELEMETRY_PAGE = """, metrics AS (
    SELECT protocol,freq_hz,name,unit,count(*) AS readings,min(value),max(value),max(t) AS latest
    FROM readings GROUP BY protocol,freq_hz,name,unit
)
SELECT protocol,freq_hz,jsonb_agg(jsonb_build_object('name',name,'unit',unit,'readings',readings,
    'min',min,'max',max) ORDER BY name,unit) AS metrics,max(latest) AS latest
FROM metrics GROUP BY protocol,freq_hz ORDER BY protocol,freq_hz LIMIT 61"""
# Aggregate large series into buckets before sorting. Only individual points
# need an item key, check state and source bounds for their links and breaks.
_TELEMETRY_DETAIL = """, metrics AS MATERIALIZED (
    SELECT name,unit,count(*) AS total,min(t) AS start_t,max(t) AS end_t,
        min(value) AS low,max(value) AS high
    FROM readings GROUP BY name,unit
), charted AS (
    SELECT *,row_number() OVER (ORDER BY name,unit) AS series
    FROM metrics ORDER BY name,unit LIMIT 13
), buckets AS (
    SELECT m.series,m.total,m.name,m.unit,min(r.t) AS t,max(r.t)+interval '1 microsecond' AS until,
        min(r.value) AS low,max(r.value) AS high,count(*) AS samples
    FROM readings r JOIN charted m ON r.name=m.name AND r.unit IS NOT DISTINCT FROM m.unit
    WHERE m.total>240
    GROUP BY m.series,m.total,m.name,m.unit,
        floor(120*extract(epoch FROM r.t-m.start_t)/(extract(epoch FROM m.end_t-m.start_t)+0.000001))
), points AS (
    SELECT m.series,m.total,m.name,m.unit,r.t,NULL AS until,NULL AS low,NULL AS high,NULL AS samples,
        e.event_key AS key,e.checked::text AS checked,r.value,s.uid AS recording,
        s.start AS source_start,s.seconds AS source_seconds
    FROM readings r JOIN charted m ON r.name=m.name AND r.unit IS NOT DISTINCT FROM m.unit
    JOIN event e ON e.id=r.event_id AND e.t=r.t JOIN recording s ON s.id=e.recording_id
    WHERE m.total<=240
    UNION ALL SELECT *,NULL,NULL,NULL,NULL,NULL,NULL FROM buckets
)
SELECT jsonb_agg(jsonb_build_object('name',name,'unit',unit,'readings',total,
    'min',low,'max',high) ORDER BY name,unit) AS metrics,max(end_t) AS latest,
    (SELECT jsonb_agg(p ORDER BY series,t,key,recording) FROM points p) AS points
FROM metrics"""
_TELEMETRY_SECONDS = 7.0
_MATCHED = """SELECT DISTINCT ON (t,key,recording) * FROM readings
    ORDER BY t DESC,key DESC,recording DESC,name LIMIT 25"""
_RECENT = f"""SELECT h.*,m.name,m.unit,m.value FROM
    (SELECT * FROM receptions ORDER BY t DESC,key DESC,recording DESC LIMIT 25) h
    LEFT JOIN LATERAL ({_ONE_READING}) m ON true ORDER BY h.t DESC,h.key DESC,h.recording DESC"""
_PACKET_COLUMNS: LiteralString = f"""e.checked::text AS checked,
    {_MARKED} OR (e.protocol_id=ANY(%(meters)s) AND {_SECURED}) AS encrypted,
    e.kind::text AS kind,e.fields,r.path,NULL AS mp3,
    (SELECT name FROM protocol WHERE id=e.protocol_id) AS type"""
_PACKET_WHERE: LiteralString = f"""e.kind IN ('frame','message') AND e.protocol_id=ANY(%(types)s)
    AND (%(check)s::check_state IS NULL OR e.checked=%(check)s) AND {_TIME}"""
_PACKET_FILTERS = ("symbol_rate", "variant", "address", "path")


def _text(request: Request, name: str) -> str | None:
    value = request.query_params.get(name, "").strip()
    if len(value) > 256 or "\x00" in value:
        raise Problem("bad_filter", f"{name} must be short text.")
    return value or None


def _times(request: Request) -> Row:
    span = Filter.read(
        {k: request.query_params[k] for k in ("from", "to") if k in request.query_params}
    )
    return {"start": span.start, "end": span.end}


def _datetime(when: str | datetime) -> datetime:
    return datetime.fromisoformat(when) if isinstance(when, str) else when


def _item(row: Row) -> Row:
    """The source item of a heard frame or a reading, with no database row numbers."""
    when, recording = row["t"], row["recording"]
    return {
        "key": row["key"],
        "recording": str(recording).replace("-", ""),
        "t": stamp(_datetime(when)),
        "checked": row["checked"],
    }


def _reception(row: Row, reading: Row | None) -> Row:
    if row["encrypted"]:
        state = "encrypted"
    elif reading is not None:
        state = "measured"
    elif row["incomplete"] or row["checked"] != "passed":
        state = "not_decoded"
    else:
        state = "missing"
    return _item(row) | {
        "reading_state": state,
        **{
            name: reading[name] if reading is not None else None
            for name in ("name", "unit", "value")
        },
    }


def _series(rows: list[Row]) -> list[Row]:
    series: dict[tuple[str, str | None], Row] = {}
    for row in rows:
        if row["series"] > 12:
            break
        name, unit, total = row["name"], row["unit"], row["total"]
        one = series.setdefault(
            (name, unit), {"name": name, "unit": unit, "readings": total, "points": []}
        )
        if total > 240:
            one.setdefault("buckets", []).append({
                "t": stamp(_datetime(row["t"])), "until": stamp(_datetime(row["until"])),
                "min": row["low"], "max": row["high"], "samples": row["samples"],
            })  # fmt: skip
            continue
        # Only claim continuity where the source recordings meet. Do not bridge a known gap,
        # even if it is shorter than the chart's six-hour break between readings.
        start, seconds = _datetime(row["source_start"]).timestamp(), row["source_seconds"]
        point = _item(row) | {"value": row["value"], "break_before": False}
        if one["points"]:
            prior = one["points"][-1]
            point["break_before"] = row["recording"] != prior["_source"] and (
                prior["_end"] is None or start > prior["_end"]
            )
        one["points"].append(
            point
            | {
                "_source": row["recording"],
                "_end": start + seconds if seconds is not None else None,
            }
        )
    for one in series.values():
        for point in one["points"]:
            del point["_source"], point["_end"]
    return list(series.values())


async def _batteries(conn: AsyncConnection, found: list[Row]) -> None:
    # Only the latest clear, checked report in the range can say its battery is low.
    # A value or voltage alone does not establish battery state.
    heard = [entry["last_heard"] for entry in found]
    clear = [
        r
        for r in heard
        if r["checked"] == "passed" and r["reading_state"] in ("measured", "missing")
    ]
    low = set()
    if clear:
        rows = await _all(
            conn,
            f"""SELECT e.event_key AS key,r.uid AS recording
            FROM unnest(%(keys)s::text[],%(recs)s::uuid[],%(times)s::timestamptz[]) a(key,rec,t)
            JOIN recording r ON r.uid=a.rec JOIN {store.KEYED_EVENT.format(w="a")}
            WHERE e.t=a.t AND coalesce(e.fields#>>'{{decoded,battery_ok}}',
                e.fields->>'battery_ok') IN ('0','false')""",
            {
                "keys": [p["key"] for p in clear],
                "recs": [p["recording"] for p in clear],
                "times": [p["t"] for p in clear],
            },
        )
        low = {(p["key"], p["recording"].hex) for p in rows}
    for entry, report in zip(found, heard, strict=True):
        entry["battery_low"] = (report["key"], report["recording"]) in low


def _frequency(value: str) -> int:
    if value.isascii() and value.isdecimal() and 0 <= (hz := int(value)) < 2**63:
        return hz
    raise Problem("bad_frequency", "Choose a channel frequency in whole Hz.")


async def _telemetry(request: Request) -> JSONResponse:
    protocol, freq = _text(request, "protocol"), _text(request, "freq_hz")
    cursor = request.query_params.get("after")
    if bool(protocol) != bool(freq) or (protocol and cursor):
        raise Problem(
            "bad_channel", "Choose a protocol and frequency, or use a channel list cursor."
        )
    after, after_hz = None, None
    if cursor is not None:
        after, sep, raw = cursor.rpartition(":")
        if not sep or not after or len(after) > 256 or "\x00" in after or len(raw) > 19:
            raise Problem("bad_cursor", "Use the continuation from the channel list.")
        after_hz = _frequency(raw)
    values = _times(request) | {
        "name": _text(request, "name"),
        "unit": _text(request, "unit"),
        "protocol": protocol,
        "freq_hz": _frequency(freq) if freq else None,
        "after_protocol": after,
        "after_hz": after_hz,
        "meter_types": list(_METERS),
    }
    sql = _telemetry_readings(bool(protocol))
    # Share one deadline between checkout and the query. PostgreSQL also has
    # its own limit, even if the caller disappears.
    rows: list[Row]
    try:
        async with (
            asyncio.timeout(_TELEMETRY_SECONDS),
            request.app.state.db.read(_TELEMETRY_SECONDS) as conn,
        ):
            await _there(conn)
            points = []
            if protocol:
                [detail] = await _all(conn, f"{sql} {_TELEMETRY_DETAIL}", values)
                points = detail.pop("points") or []
                rows = (
                    [detail | {"protocol": protocol, "freq_hz": values["freq_hz"]}]
                    if detail["metrics"]
                    else []
                )
            else:
                rows = await _all(conn, f"{sql} {_TELEMETRY_PAGE}", values)
    except (TimeoutError, QueryCanceled) as error:
        raise Problem(
            "too_slow", "Telemetry took too long. Choose a shorter date range.", 504
        ) from error
    channels = rows[:60]
    for row in channels:
        row["latest"] = stamp(row["latest"])
        row["title"] = title(row["protocol"])
    following = None
    if len(rows) > 60:
        edge = channels[-1]
        following = f"{edge['protocol']}:{edge['freq_hz']}"
    return JSONResponse(
        {
            "channels": channels,
            "after": following,
            "next": following,
            "series": _series(points),
            "more_series": bool(points and points[-1]["series"] > 12),
        }
    )


async def devices(request: Request) -> JSONResponse:
    """List sensors, meters or telemetry, or give one device or channel's readings."""
    tab = request.query_params.get("tab", "sensors")
    if tab == "telemetry":
        return await _telemetry(request)
    if tab not in ("sensors", "meters"):
        raise Problem("bad_tab", "Choose sensors, meters or telemetry.")
    given, after = _text(request, "device"), _text(request, "after")
    who = ids.Identity.parse(given) if given else None
    edge = ids.Identity.parse(after) if after else None
    if (who and who.network) or (edge and edge.network):
        raise Problem("bad_identity", "The search copy does not store device networks yet.")
    name, unit = _text(request, "name"), _text(request, "unit")
    values = _times(request) | {
        "meters": tab == "meters",
        "meter_types": list(_METERS),
        "scheme": who.scheme if who else None,
        "device": who.value if who else None,
        "after_scheme": edge.scheme if edge else None,
        "after_device": edge.value if edge else None,
        "name": name,
        "unit": unit,
        "only_matching": who is None and (name is not None or unit is not None),
    }
    async with request.app.state.db.read() as conn:
        await _there(conn)
        # A queued harvest has not changed the search copy. Compare the actual load stamps.
        indexed = not who and bool(await refresh.existing(conn, "viewer_derived.device_total"))
        changed = []
        if indexed:
            changed = await _all(
                conn,
                f"""SELECT recording FROM ({await refresh._stamps(conn)}) s
                FULL JOIN (SELECT recording,max(stamp) FILTER (WHERE step=%(step)s) AS stamp
                    FROM viewer_derived.loaded WHERE step IN (%(step)s,%(previous)s)
                    GROUP BY recording) l USING(recording)
                WHERE (s.stamp IS DISTINCT FROM l.stamp OR s.recording IS NULL)
                AND (NOT ({totals.NO_DEVICES}) OR EXISTS (
                    SELECT FROM viewer_derived.device_total d WHERE d.recording=s.recording))""",
                {"step": totals.STEP, "previous": totals.PREVIOUS},
            )
        reports = _reports(indexed and not changed)
        if indexed and not values["start"] and not values["end"]:
            if changed:
                await conn.execute("SET LOCAL jit=off")
                values["changed"] = [row["recording"] for row in changed]
            query = f"{_DURING if changed else _CURRENT} {_PAGE}"
        else:
            query = f"{reports} {_DEVICE_LIST}"
        rows = await _all(conn, query, values)
        recent, points = [], []
        if who and rows:
            recent = await _all(conn, f"{reports} {_MATCHED if name or unit else _RECENT}", values)
            points = await _all(conn, f"{reports} {_SERIES}", values)
        found: list[Row] = []
        for row in rows[:60]:
            device = _public(row)
            last = row["last_measured"]
            heard = row["last_heard"]
            latest = _reception(last, last) if last else None
            reception = _reception(heard, row["heard_value"])
            other = None
            if (
                latest
                and latest != reception
                and all(latest[k] == reception[k] for k in ("key", "recording"))
            ):
                other, reception = reception, latest
            found.append({"device": device, "receptions": row["receptions"], "readings": row["readings"],
                          "freq_hz": heard["freq_hz"], "interval_s": heard["interval_s"],
                          "names": row["names"] or [], "units": row["units"] or [],
                          "last_heard": reception, "last_measured": latest, "also_heard": other})  # fmt: skip
        await _batteries(conn, found)
        if found and await refresh.existing(conn, "viewer.name"):
            await _name(conn, [row["device"] for row in found])
    following = found[-1]["device"]["id"] if len(rows) > 60 else None
    return JSONResponse(
        {
            "devices": found,
            "after": following,
            "next": following,
            "series": _series(points),
            "more_series": bool(points and points[-1]["series"] > 12),
            "recent": [_reception(row, row if row["name"] is not None else None) for row in recent],
        }
    )


def _packet(row: Row) -> Row:
    # Do not let the list or its filters inspect text, raw bytes or arbitrary decoder fields.
    # Use the item panel's disclosure decision for each value within this fixed projection.
    item = _Item(row, {})

    def value(*names: str) -> Any:
        for name in names:
            found = item.value(name)
            if found is not None:
                return _placeless(found) if item.hidden((name,), found) is None else None
        return None

    def label(*names: str) -> str | None:
        found = value(*names)
        return str(found) if type(found) in (str, int) else None

    mode = row["type"]
    # Packet decoders call the wire rate "speed". In an APRS position that name can be movement.
    rate = value("symbol_rate", "speed") if mode in _AX25 else value("symbol_rate")
    try:
        rate = None if isinstance(rate, bool) else float(rate)
    except TypeError, ValueError, OverflowError:
        rate = None
    routes_packets = mode in _AX25
    # Say when this type's path is withheld without revealing whether one was stored.
    path_hidden = routes_packets and row["encrypted"] and not content.shows(("path",), [])
    path = value("path") if routes_packets and not path_hidden else None
    hops = (
        [hop for hop in path if isinstance(hop, str) and item.hidden(("path",), hop) is None]
        if isinstance(path, list)
        else []
    )
    payload = None
    if mode in _MESH:
        present = _flag(value("payload_crc_present"))
        checked = _flag(value("payload_checked"))
        # A header check can pass even when the payload is truncated or its CRC is wrong.
        # The current reader records success, but does not distinguish those two other cases.
        payload = {"present": present, "passed": True if present and checked else None}
    return _item(row) | {
        "type": mode,
        "title": title(mode),
        "encrypted": row["encrypted"],
        "symbol_rate": rate if rate is not None and math.isfinite(rate) and rate > 0 else None,
        "variant": label("variant", "profile_hint"),
        "address": label("address", "destination"),
        "path": hops,
        "path_hidden": path_hidden,
        "payload_check": payload,
    }


def _matching(row: Row, filters: Row, tolerance: float) -> bool:
    if "symbol_rate" in filters:
        rate = row["symbol_rate"]
        if rate is None or abs(rate - filters["symbol_rate"]) > tolerance:
            return False
    return all(
        want in row[key] if key == "path" else row[key] == want
        for key, want in filters.items()
        if key != "symbol_rate"
    )


async def packets(request: Request) -> JSONResponse:
    """List packets or their count. Filters match only the same metadata that the list shows."""
    given = _text(request, "type")
    check = _text(request, "check")
    if check not in (None, "passed", "failed", "none"):
        raise Problem("bad_check", "Check must be passed, failed or none.")
    filters: Row = {
        key: value for key in _PACKET_FILTERS if (value := _text(request, key)) is not None
    }
    if "symbol_rate" in filters:
        try:
            rate = float(filters["symbol_rate"])
        except ValueError:
            rate = math.nan
        if not math.isfinite(rate) or rate <= 0:
            raise Problem("bad_rate", "Symbol rate must be a positive number.")
        filters["symbol_rate"] = rate
    try:
        tolerance = float(_text(request, "tolerance") or 0)
    except ValueError:
        tolerance = math.nan
    if not math.isfinite(tolerance) or tolerance < 0:
        raise Problem("bad_rate", "Use a tolerance of zero or more baud.")
    counting = request.url.path.endswith("/count")
    async with request.app.state.db.read(2 if counting else 5) as conn:
        await _there(conn)
        types = await _all(conn, "SELECT id,name FROM protocol WHERE name=ANY(%(modes)s) ORDER BY name",
                           {"modes": list(_PACKET_TYPES)})  # fmt: skip
        values = _times(request) | {
            "types": [r["id"] for r in types if not given or r["name"] == given],
            "meters": [r["id"] for r in types if r["name"] in _METERS],
            "check": check,
        }
        if counting and not filters:
            # The loader publishes these counts in the same transaction as the events.
            # An older harvest may still have recordings without counts.
            if (
                not values["start"]
                and not values["end"]
                and len(
                    await refresh.existing(conn, "radio.recording_activity", "radio.harvest_source")
                )
                == 2
                and not await _all(
                    conn,
                    """SELECT 1 FROM recording r LEFT JOIN harvest_source s
                    ON s.recording_id=r.id WHERE coalesce(s.loader,0)<%(version)s LIMIT 1""",
                    {"version": LOADER},
                )
            ):
                [row] = await _all(
                    conn,
                    """SELECT coalesce(sum(events),0)::bigint AS n
                    FROM recording_activity WHERE kind IN ('frame','message')
                    AND protocol_id=ANY(%(types)s) AND (%(check)s::check_state IS NULL
                    OR checked=%(check)s)""",
                    values,
                )
                return JSONResponse({"count": row["n"], "complete": True})
            [row] = await _all(
                conn,
                f"""SELECT count(*) AS n FROM
                (SELECT FROM event e WHERE {_PACKET_WHERE} LIMIT {paging.COUNTED + 1}) seen""",
                values,
            )
            found = min(row["n"], paging.COUNTED)
            return JSONResponse({"count": found, "complete": row["n"] == found})
        # The filtered count stops after a bounded read, not a scan of all private JSON. A
        # list cursor advances past candidates that did not match, even on an empty page.
        after = request.query_params.get("after")
        clock = Clock(0.8)
        for _ in range(10):
            found = await paging.page(conn, after, limit=1000 if counting else 60,
                                      where=_PACKET_WHERE, params=values, columns=_PACKET_COLUMNS)  # fmt: skip
            items = [
                row for raw in found.items if _matching(row := _packet(raw), filters, tolerance)
            ]
            after = found.after
            if counting or items or not after or clock.left <= 0:
                break
    if counting:
        return JSONResponse({"count": len(items), "complete": found.after is None})
    return JSONResponse({"items": items, "after": found.after, "next": found.after,
                         "types": [{"type": r["name"], "title": title(r["name"])} for r in types]})  # fmt: skip


routes = [Route("/devices", devices), Route("/packets", packets), Route("/packets/count", packets)]
