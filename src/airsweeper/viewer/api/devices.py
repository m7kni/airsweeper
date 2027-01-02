"""Read named devices and telemetry from the search copy, not from the radios or files."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import unquote

from psycopg import AsyncConnection
from psycopg.errors import QueryCanceled
from psycopg.types.json import Jsonb
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer import content, ids, refresh
from airsweeper.viewer.api.items import _all
from airsweeper.viewer.api.search import _there
from airsweeper.viewer.api.summary import _name, _public
from airsweeper.viewer.edits import store
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.names import title
from airsweeper.viewer.paging import stamp
from airsweeper.viewer.query.filter import Filter
from airsweeper.viewer.refresh import devices as totals

Row = dict[str, Any]
_METERS = totals.METERS
_TIME = """(%(start)s::timestamptz IS NULL OR e.t>=%(start)s)
    AND (%(end)s::timestamptz IS NULL OR e.t<%(end)s)"""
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


_PARTY_TIME = """(%(start)s::timestamptz IS NULL OR t>=%(start)s)
    AND (%(end)s::timestamptz IS NULL OR t<%(end)s)"""


def _reports(indexed: bool, *, samples: bool = False) -> str:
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
    if samples:
        parties = """(SELECT p.* FROM party p JOIN jsonb_to_recordset(%(visible)s)
            AS v(scheme text,device text) ON (p.scheme,p.value)=(v.scheme,v.device))"""
    heard = f"SELECT party_id,event_id,role FROM event_party WHERE party_id=p.id AND {_PARTY_TIME}"
    if samples:
        heard += " ORDER BY t DESC,event_id DESC LIMIT 48"
    return f"""WITH reports AS (
    SELECT {totals.REPORT},%(meters)s AS meters,r.start AS source_start,r.seconds AS source_seconds
    FROM {parties} p CROSS JOIN LATERAL (SELECT party_id,event_id,array_agg(role) AS roles
        FROM ({heard}) candidates GROUP BY party_id,event_id) x
    CROSS JOIN LATERAL (SELECT * FROM event WHERE id=x.event_id OFFSET 0) e
    JOIN recording r ON r.id=e.recording_id
    LEFT JOIN protocol k ON k.id=e.protocol_id
    WHERE {totals.IS_DEVICE} AND %(meters)s={totals.METER}
        AND (%(protocol)s::text IS NULL OR k.name=%(protocol)s)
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

# Project the same columns as the per-recording totals. The rich directory can use
# one ranking and filtering query on either source, without changing loader summaries.
_RANGE_COUNTS = f""", counts AS MATERIALIZED (
    SELECT h.recording,h.meters,h.scheme,h.device,false AS measured,h.reports,h.t,h.key,h.checked,
        h.encrypted,h.incomplete,m.name,m.unit,m.value,h.freq_hz,h.first_t
    FROM ({totals.HEADS}) h LEFT JOIN LATERAL ({_ONE_READING}) m ON true
    UNION ALL
    SELECT recording,meters,scheme,device,true,1,t,key,checked,encrypted,incomplete,
        name,unit,value,freq_hz,NULL FROM available
),"""
_LOW = """coalesce(e.fields#>>'{decoded,battery_ok}',e.fields->>'battery_ok') IN ('0','false')"""
_BROWSE = f"""directory AS NOT MATERIALIZED (
    SELECT * FROM counts d WHERE meters=%(meters)s
    AND (%(family)s::text IS NULL OR scheme=%(family)s)
    AND (%(q)s::text IS NULL OR strpos(lower(d.scheme||'::'||d.device),lower(%(q)s))>0
        OR (d.scheme,d.device) IN (SELECT * FROM unnest(%(named_schemes)s::text[],%(named_devices)s::text[])))
), latest_report AS (
    SELECT DISTINCT ON (scheme,device) d.*,{_STATS} FROM directory d WHERE NOT measured
    WINDOW w AS (PARTITION BY scheme,device) ORDER BY scheme,device,t DESC,key DESC,recording DESC
), latest_reading AS (
    SELECT DISTINCT ON (scheme,device) d.*,sum(reports) OVER (PARTITION BY scheme,device)::bigint AS n
    FROM directory d WHERE measured AND {_MATCH} ORDER BY scheme,device,t DESC,key DESC,recording DESC,name
), ranked AS (
    SELECT h.*,coalesce(m.n,0) AS reading_count,to_jsonb(m) AS last_measured,
        (coalesce(h.interval_s,0)>0 AND extract(epoch FROM (%(as_of)s::timestamptz-h.t))
            >greatest(3600,3*h.interval_s)) AS stale
    FROM latest_report h LEFT JOIN latest_reading m USING(scheme,device)
    WHERE (NOT %(only_matching)s OR m.n>0)
    AND (%(freq)s::bigint IS NULL OR h.freq_hz=%(freq)s)
    AND (%(checked)s::text IS NULL OR h.checked=%(checked)s)
    AND (%(low_battery)s::boolean IS NULL OR %(low_battery)s=(h.checked='passed'
        AND NOT h.encrypted AND NOT h.incomplete AND EXISTS (
            SELECT FROM recording r JOIN {store.KEYED_EVENT.format(w="h")}
            WHERE r.uid=h.recording AND e.t=h.t AND {_LOW})))
), weights AS (
    SELECT *,CASE %(sort)s WHEN 'receptions' THEN receptions WHEN 'readings' THEN reading_count
        WHEN 'frequency' THEN -(freq_hz::numeric) WHEN 'interval' THEN -coalesce(interval_s,'Infinity'::numeric)
        WHEN 'stale' THEN stale::int ELSE 0 END AS weight
    FROM ranked WHERE %(stale)s::boolean IS NULL OR stale=%(stale)s
), page AS (
    SELECT * FROM weights h WHERE %(weight)s::numeric IS NULL OR
        (h.weight,h.t,h.scheme,h.device)<(%(weight)s,%(edge_t)s,%(edge_scheme)s,%(edge_device)s)
    ORDER BY h.weight DESC,h.t DESC,h.scheme DESC,h.device DESC LIMIT 61
)
SELECT h.scheme,h.device AS value,h.receptions,h.reading_count AS readings,h.t,h.weight,h.stale,
    to_jsonb(h) AS last_heard,CASE WHEN h.name IS NOT NULL THEN to_jsonb(h) END AS heard_value,
    h.last_measured,a.names,a.units,b.metrics
FROM page h LEFT JOIN LATERAL (
    SELECT array_agg(DISTINCT name) AS names,array_agg(DISTINCT unit) FILTER (WHERE unit IS NOT NULL) AS units
    FROM counts WHERE meters=%(meters)s AND measured AND (scheme,device)=(h.scheme,h.device)
) a ON true LEFT JOIN LATERAL (
    SELECT jsonb_agg(jsonb_build_object('name',name,'unit',unit,'value',value,'t',t)
        ORDER BY t DESC,name,unit) AS metrics FROM (
        SELECT * FROM (
            SELECT DISTINCT ON (name,unit) name,unit,value,t FROM counts
            WHERE meters=%(meters)s AND measured AND (scheme,device)=(h.scheme,h.device) AND {_MATCH}
            ORDER BY name,unit,t DESC,key DESC,recording DESC
        ) latest ORDER BY t DESC,name,unit LIMIT 4
    ) preview
) b ON true ORDER BY h.weight DESC,h.t DESC,h.scheme DESC,h.device DESC"""
_CHOICES = """SELECT coalesce(array_agg(DISTINCT name ORDER BY name) FILTER (WHERE name IS NOT NULL),'{}') AS names,
    coalesce(array_agg(DISTINCT unit ORDER BY unit) FILTER (WHERE unit IS NOT NULL),'{}') AS units"""
_SORTS = ("last_heard", "receptions", "readings", "frequency", "interval", "stale")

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


async def _protections(conn: AsyncConnection, rows: list[Row]) -> None:
    """Attach the protection tier and clear-header state to device receptions."""
    places = {
        (row["key"], row["recording"]) for row in rows if row.get("key") and row.get("recording")
    }
    if not places:
        return
    keys = [key for key, _ in sorted(places)]
    recordings = [rec for _, rec in sorted(places)]
    found = await _all(
        conn,
        f"""SELECT w.key,replace(r.uid::text,'-','') AS recording,
            {content.PROTECTION} AS protection,{content.HEADER_ONLY} AS header_only,
            {content.KEY_SOURCE} AS key_source
        FROM unnest(%(keys)s::text[],%(recordings)s::uuid[]) w(key,recording)
        JOIN recording r ON r.uid=w.recording JOIN {store.KEYED_EVENT.format(w="w")}""",
        {"keys": keys, "recordings": recordings},
    )
    by_place = {(one["key"], one["recording"]): one for one in found}
    for row in rows:
        one = by_place.get((row.get("key"), row.get("recording")))
        if one is None:
            continue
        row["protection"] = one["protection"]
        row["header_only"] = bool(one["header_only"])
        if one["key_source"] is not None:
            row["key_source"] = one["key_source"]
        else:
            row.pop("key_source", None)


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
            WHERE e.t=a.t AND {_LOW}""",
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


def _boolean(request: Request, name: str) -> bool | None:
    value = _text(request, name)
    if value not in (None, "true", "false"):
        raise Problem("bad_filter", f"{name} must be true or false.")
    return None if value is None else value == "true"


def _paging(values: Row, extra: Row, after: str | None) -> tuple[str, Row]:
    # The cursor holds the public sort tuple, not an offset or an internal row number.
    # Freeze the stale reference time across pages and reject reuse with another selection.
    scope = hashlib.sha256(
        json.dumps(values | extra, default=str, sort_keys=True).encode()
    ).hexdigest()
    result: Row = {
        "as_of": values["end"] or datetime.now(UTC),
        "weight": None,
        "edge_t": None,
        "edge_scheme": None,
        "edge_device": None,
    }
    if not after:
        return scope, result
    try:
        if not after.startswith("d1.") or len(after) > 4096:
            raise ValueError
        saved, at, rank, t, scheme, device = json.loads(
            base64.b64decode(after[3:], altchars=b"-_", validate=True)
        )
        if saved != scope or not all(
            isinstance(v, str) and "\x00" not in v for v in (at, rank, t, scheme, device)
        ):
            raise ValueError
        ref, edge = datetime.fromisoformat(at), datetime.fromisoformat(t)
        weight = Decimal(rank)
        if (
            not ref.tzinfo
            or not edge.tzinfo
            or (not weight.is_finite() and weight != Decimal("-Infinity"))
        ):
            raise ValueError
        if weight.is_finite() and (weight.adjusted() > 30 or weight.adjusted() < -30):
            raise ValueError
        result.update(as_of=ref, weight=weight, edge_t=edge, edge_scheme=scheme, edge_device=device)
    except (ValueError, TypeError, InvalidOperation) as error:
        raise Problem(
            "list_expired", "This device list has expired. Load it again from the start.", 410
        ) from error
    return scope, result


def _continuation(scope: str, as_of: datetime, row: Row) -> str:
    edge = [scope, stamp(as_of), str(row["weight"]), stamp(row["t"]), row["scheme"], row["value"]]
    return "d1." + base64.urlsafe_b64encode(json.dumps(edge).encode()).decode()


async def _like_names(conn: AsyncConnection, q: str | None) -> Row:
    names: list[ids.Identity] = []
    if q and await refresh.existing(conn, "viewer.name"):
        rows = await conn.execute(
            "SELECT identity FROM viewer.name WHERE strpos(lower(name),lower(%s))>0", (q,)
        )
        async for (identity,) in rows:
            try:
                who = ids.Identity.parse(identity)
            except Problem:
                continue
            if not who.network:
                names.append(who)
    return {
        "named_schemes": [one.scheme for one in names],
        "named_devices": [one.value for one in names],
    }


async def _choices(conn: AsyncConnection, archive: str | None, values: Row) -> Row:
    if archive:
        query = f"{archive.rstrip(',')} {_CHOICES} FROM counts WHERE meters=%(meters)s AND measured"
    else:
        query = f"{_reports(False)} {_CHOICES} FROM available"
    [choices] = await _all(
        conn, query, values | dict.fromkeys(("start", "end", "name", "unit", "protocol"))
    )
    return choices


async def _trends(conn: AsyncConnection, rows: list[Row], values: Row) -> None:
    metrics = {}
    visible = []
    for row in rows:
        if row["metrics"]:
            visible.append({"scheme": row["scheme"], "device": row["value"]})
        for metric in row["metrics"] or ():
            metric["t"] = stamp(_datetime(metric["t"]))
            metric["points"] = []
            metrics[(row["scheme"], row["value"], metric["name"], metric["unit"])] = metric
    if not visible:
        return
    found = await _all(conn, f"""{_reports(False, samples=True)}
        SELECT DISTINCT ON (scheme,device,name,unit,t) scheme,device,name,unit,t,value,recording
        FROM readings ORDER BY scheme,device,name,unit,t,key DESC,recording DESC""",
        values | {"visible": Jsonb(visible)})  # fmt: skip
    prior: dict[tuple, Any] = {}
    for row in found:
        key = (row["scheme"], row["device"], row["name"], row["unit"])
        if metric := metrics.get(key):
            metric["points"].append(
                {
                    "t": stamp(row["t"]),
                    "value": row["value"],
                    "break_before": key in prior and prior[key] != row["recording"],
                }
            )
            prior[key] = row["recording"]


async def devices(request: Request) -> JSONResponse:
    """List sensors, meters or telemetry, or give one device or channel's readings."""
    tab = request.query_params.get("tab", "sensors")
    if tab == "telemetry":
        return await _telemetry(request)
    if tab not in ("sensors", "meters"):
        raise Problem("bad_tab", "Choose sensors, meters or telemetry.")
    given = _text(request, "device")
    who = ids.Identity.parse(given) if given else None
    after = request.query_params.get("after")
    sort = _text(request, "sort")
    if sort is not None and sort not in _SORTS:
        raise Problem(
            "bad_sort", "Choose last heard, receptions, readings, frequency, interval or stale."
        )
    freq, checked, q = (_text(request, key) for key in ("freq", "checked", "q"))
    if checked not in (None, "passed", "failed", "none"):
        raise Problem("bad_check", "Check must be passed, failed or none.")
    extra = {
        "sort": sort,
        "q": q,
        "family": _text(request, "scheme"),
        "freq": _frequency(freq) if freq else None,
        "stale": _boolean(request, "stale"),
        "low_battery": _boolean(request, "low_battery"),
        "checked": checked,
    }
    protocol = _text(request, "protocol")
    rich = not who and (
        any(v is not None for v in extra.values())
        or protocol
        or _text(request, "profile") == "1"
        or (after and after.startswith("d1."))
    )
    old_after = None if rich else _text(request, "after")
    edge = ids.Identity.parse(old_after) if old_after else None
    if (who and who.network) or (edge and edge.network):
        raise Problem("bad_identity", "The search copy does not store device networks yet.")
    name, unit = _text(request, "name"), _text(request, "unit")
    values: Row = _times(request) | {
        "meters": tab == "meters",
        "meter_types": list(_METERS),
        "scheme": who.scheme if who else None,
        "device": who.value if who else None,
        "after_scheme": edge.scheme if edge else None,
        "after_device": edge.value if edge else None,
        "name": name,
        "unit": unit,
        "protocol": protocol,
        "only_matching": who is None and (name is not None or unit is not None),
    }
    if rich:
        scope, place = _paging(values, extra, after)
        values |= extra | place
        if q and "::" in q and "\x00" not in (decoded := unquote(q)):
            values["q"] = decoded
    choices = None
    following = None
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
        archive = (_DURING if changed else _CURRENT) if indexed else None
        if changed:
            values["changed"] = [row["recording"] for row in changed]
        by_totals = archive and not values["start"] and not values["end"] and not protocol
        if rich:
            values |= await _like_names(conn, q)
            query = f"{archive if by_totals else reports + _RANGE_COUNTS} {_BROWSE}"
        else:
            query = f"{archive} {_PAGE}" if by_totals else f"{reports} {_DEVICE_LIST}"
        rows = await _all(conn, query, values)
        if rich:
            choices = await _choices(conn, archive, values)
            await _trends(conn, rows[:60], values)
            if len(rows) > 60:
                following = _continuation(scope, values["as_of"], rows[59])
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
            if rich:
                found[-1].update(metrics=row["metrics"] or [], stale=row["stale"])
        await _batteries(conn, found)
        if found and await refresh.existing(conn, "viewer.name"):
            await _name(conn, [row["device"] for row in found])
        recent_rows = [_reception(row, row if row["name"] is not None else None) for row in recent]
        receptions = [
            item
            for entry in found
            for item in (entry["last_heard"], entry["last_measured"], entry["also_heard"])
            if item is not None
        ] + recent_rows
        await _protections(conn, receptions)
    if not rich and len(rows) > 60:
        following = found[-1]["device"]["id"]
    return JSONResponse(
        {
            "devices": found,
            "after": following,
            "next": following,
            "series": _series(points),
            "more_series": bool(points and points[-1]["series"] > 12),
            "recent": recent_rows,
        }
        | ({"choices": choices} if choices is not None else {})
    )


routes = [Route("/devices", devices)]
