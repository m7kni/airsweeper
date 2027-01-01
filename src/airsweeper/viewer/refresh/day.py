"""Make short London day pages in the worker. A late recording can change other days too."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, LiteralString
from uuid import UUID
from zoneinfo import ZoneInfo

from psycopg import AsyncConnection, Error
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from airsweeper.viewer import civil, content, files, jobs, refresh, unknown
from airsweeper.viewer.db import Database
from airsweeper.viewer.ids import Identity
from airsweeper.viewer.paging import stamp
from airsweeper.viewer.query.conversations import _members
from airsweeper.viewer.refresh import devices, pictures, summaries

STEP = "viewer-days"
ZONE = ZoneInfo("Europe/London")
HISTORY = 28
Row = dict[str, Any]


def bounds(day: date, zone: ZoneInfo = ZONE) -> civil.Span:
    return civil.bounds(day, zone)


# Count even a recording that straddles midnight without an item on one side.
# As in Analysis, the upper band edge and the end of the recording are exclusive.
_SPANS = """WITH source AS (
    SELECT start,start+seconds*interval '1 second' AS finish,
        CASE WHEN rate>0 AND centre_hz IS NOT NULL THEN
            int8range(centre_hz-rate/2,centre_hz+(rate+1::bigint)/2) END AS band
    FROM recording WHERE uid=%(rec)s),
    days AS (
        SELECT generate_series((start AT TIME ZONE 'Europe/London')::date,
            greatest((start AT TIME ZONE 'Europe/London')::date,
                ((finish-interval '1 microsecond') AT TIME ZONE 'Europe/London')::date),
            interval '1 day')::date AS day FROM source
        UNION SELECT day FROM viewer_derived.day_count WHERE recording=%(rec)s)
    INSERT INTO viewer_derived.day_span
    SELECT %(rec)s,day,band,CASE WHEN finish>start THEN tstzrange(start,finish) *
        tstzrange(day::timestamp AT TIME ZONE 'Europe/London',
            (day+1)::timestamp AT TIME ZONE 'Europe/London') END
    FROM days CROSS JOIN source"""

_ITEM_COUNTS = f"""e.freq_hz,p.name,min(e.t),max(e.t),
        count(*) FILTER (WHERE e.kind='call'),count(*) FILTER (WHERE e.kind='message'),
        count(*) FILTER (WHERE e.kind='signal'),count(*) FILTER (WHERE e.kind='frame'),
        count(*) FILTER (WHERE e.checked='passed' AND EXISTS (
            SELECT FROM radio.position o LEFT JOIN radio.call c ON c.event_id=o.event_id
            WHERE o.event_id=e.id AND NOT {content.ENCRYPTED}))
    FROM radio.event e LEFT JOIN radio.protocol p ON p.id=e.protocol_id"""
_COUNTS = f"""INSERT INTO viewer_derived.day_count
    SELECT %(rec)s,(e.t AT TIME ZONE 'Europe/London')::date,{_ITEM_COUNTS}
    WHERE e.recording_id=(SELECT id FROM radio.recording WHERE uid=%(rec)s)
    GROUP BY 2,3,4"""


def _extra_devices(scope: LiteralString) -> LiteralString:
    # Start with the few telemetry protocols so the event lookup can use the
    # protocol/time index. Fetch the links by the resulting keys as a set; a
    # join alone can hash the entire party history on an overestimate. Group
    # by public identity, since a different network party can carry its legacy role.
    legacy = f"(a.role='device' AND {devices.FRAME})"
    return f"""WITH candidates AS MATERIALIZED (
        SELECT e.id,e.t,e.kind,k.name AS protocol
        FROM (SELECT id,name FROM protocol WHERE name IN ({devices.PROTOCOLS}) OFFSET 0) k
        CROSS JOIN LATERAL (
            SELECT e.id,e.t,e.kind FROM event e WHERE e.protocol_id=k.id AND {scope}
            AND ({devices.FRAME} OR {devices.OBSERVATION}) OFFSET 0
        ) e
    )
    SELECT e.t,p.scheme,p.value FROM candidates e
    JOIN event_party a ON a.event_id=e.id AND a.event_id=ANY(ARRAY(SELECT id FROM candidates))
    JOIN party p ON p.id=a.party_id
    LEFT JOIN {devices.DEVICE_ROLES}
        ON (roles.protocol,roles.scheme,roles.role)=(e.protocol,p.scheme,a.role)
    WHERE {legacy} OR roles.protocol IS NOT NULL
    GROUP BY e.id,e.t,p.scheme,p.value
    HAVING NOT bool_or({legacy})"""


# A family is the worker's measured group. Keep its representative signal, so that
# the link still names that signal after the owner splits or merges a group.
_SEEN = f"""INSERT INTO viewer_derived.day_seen
    SELECT %(rec)s,(t AT TIME ZONE 'Europe/London')::date,kind,scheme,value,t,hz,key
    FROM (
        SELECT DISTINCT ON (kind,scheme,value) * FROM (
            SELECT CASE role WHEN 'group' THEN 'talkgroup' ELSE 'device' END AS kind,
                i.scheme,i.value,h.first_t AS t,NULL::bigint AS hz,NULL::text AS key
            FROM viewer_derived.party_hour h JOIN viewer_derived.identity i ON i.id=h.identity
            WHERE recording=%(rec)s AND role IN ('device','group')
            UNION ALL SELECT 'device',scheme,value,t,NULL,NULL
            FROM ({_extra_devices("e.recording_id=(SELECT id FROM radio.recording WHERE uid=%(rec)s)")}) extra
            UNION ALL SELECT 'protocol','',protocol,first_t,hz,NULL
            FROM viewer_derived.day_count WHERE recording=%(rec)s AND protocol NOT IN ('unknown','')
            UNION ALL SELECT 'unknown','',family::text,t,freq_hz,key
            FROM viewer_derived.unknown_signal WHERE recording=%(rec)s
        ) subjects ORDER BY kind,scheme,value,t,hz,key
    ) firsts"""

# Before removing the old rows and after adding the new rows, revisit the next
# sighting of each subject, even if it lies months beyond the rate comparison.
_DIRTY = """WITH changed AS (
        SELECT day FROM viewer_derived.day_span WHERE recording=%(rec)s),
    revisit AS (
        SELECT day FROM changed
        UNION SELECT p.day FROM viewer_derived.day_page p JOIN changed c
            ON p.day>c.day AND p.day<=c.day+%(history)s
        UNION SELECT following.day FROM viewer_derived.day_seen a CROSS JOIN LATERAL (
            SELECT b.day FROM viewer_derived.day_seen b
            WHERE (b.kind,b.scheme,b.value)=(a.kind,a.scheme,a.value)
              AND b.day>a.day ORDER BY b.day LIMIT 1) following
        WHERE a.recording=%(rec)s)
    INSERT INTO viewer_derived.day_page(day) SELECT day FROM revisit ORDER BY day
    ON CONFLICT(day) DO UPDATE SET due=now() WHERE day_page.due IS NULL"""


# A new device classification also invalidates prepared days from older workers.
@refresh.step(STEP, depends=(summaries.PARTIES, pictures.STEP, unknown.STEP, devices.STEP))
async def replace(conn: AsyncConnection, recording: UUID) -> None:
    """Refresh contributions atomically with the recording stamp, including on removal."""
    args = {"rec": recording, "history": HISTORY}
    await conn.execute(_DIRTY, args)
    for table in ("span", "count", "seen"):
        await conn.execute(
            f"DELETE FROM viewer_derived.day_{table} WHERE recording=%s".encode(), (recording,)
        )
    await conn.execute(_COUNTS, args)
    await conn.execute(_SPANS, args)
    await conn.execute(_SEEN, args)
    await conn.execute(_DIRTY, args)


async def _rows(conn: AsyncConnection, sql: str, params: Row) -> list[Row]:
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(sql.encode(), params)
        return await cursor.fetchall()


# Merge overlaps before adding seconds. The same channel may have been covered
# by a wider, narrower or shifted passband on any of the preceding days.
_TOTAL = """SELECT count(*) AS recordings,
        count(*) FILTER (WHERE band IS NULL OR span IS NULL OR isempty(span)) AS incomplete,
        coalesce((SELECT sum(extract(epoch FROM upper(x)-lower(x)))::float8
            FROM unnest(range_agg(span)) x),0) AS seconds
    FROM viewer_derived.day_span WHERE day=%(day)s"""

_BANDS = """WITH found AS (
        SELECT recording,sum(calls+messages+signals+frames) AS items
        FROM viewer_derived.day_count WHERE day=%(day)s GROUP BY recording),
    recorded AS (
        SELECT band,range_agg(span) AS spans,coalesce(sum(items),0)::bigint AS heard
        FROM viewer_derived.day_span LEFT JOIN found USING(recording)
        WHERE day=%(day)s AND band IS NOT NULL AND NOT isempty(span) GROUP BY band),
    amounts AS (
        SELECT band,heard,(SELECT sum(extract(epoch FROM upper(x)-lower(x)))::float8
            FROM unnest(spans) x) AS seconds FROM recorded)
    SELECT lower(band) AS low,upper(band) AS high,seconds,heard,count(*) OVER () AS total
    FROM amounts ORDER BY seconds DESC,band LIMIT 24"""

# Suppress a past band if even part of it was covered today. A change of
# centre frequency or sample rate alone is no evidence of a missing band.
_ABSENT = """WITH previous AS (
        SELECT band,range_agg(span) AS spans FROM viewer_derived.day_span
        WHERE day>=%(since)s AND day<%(day)s AND band IS NOT NULL AND NOT isempty(span)
        GROUP BY band)
    SELECT lower(band) AS low,upper(band) AS high,count(*) OVER () AS total,
        (SELECT sum(extract(epoch FROM upper(x)-lower(x)))::float8 FROM unnest(spans) x) AS seconds
    FROM previous p WHERE NOT EXISTS (SELECT FROM viewer_derived.day_span b
        WHERE b.day=%(day)s AND b.band && p.band AND NOT isempty(b.span))
    ORDER BY seconds DESC,band LIMIT 6"""

_CHANNELS = """WITH activity AS (
        SELECT hz,day,calls+messages+signals AS items,
            coalesce(band @> hz AND span @> first_t AND span @> last_t,false) AS covered
        FROM viewer_derived.day_count {span_join} viewer_derived.day_span USING(recording,day)
        WHERE day BETWEEN %(since)s AND %(day)s AND calls+messages+signals>0),
    totals AS (
        SELECT hz,sum(items) FILTER (WHERE day=%(day)s)::bigint AS items,
            coalesce(sum(items) FILTER (WHERE day<%(day)s),0)::bigint AS past,
            bool_and(covered) FILTER (WHERE day=%(day)s) AS valid,
            bool_and(covered) AS comparable
        FROM activity GROUP BY hz HAVING bool_or(day=%(day)s)),
    coverage AS (
        SELECT n.hz,b.day,range_agg(b.span) AS spans
        FROM totals n JOIN viewer_derived.day_span b ON b.band @> n.hz
        WHERE b.day BETWEEN %(since)s AND %(day)s AND NOT isempty(b.span) GROUP BY 1,2),
    lengths AS (
        SELECT hz,count(DISTINCT day) FILTER (WHERE day<%(day)s) AS past_days,
            sum(extract(epoch FROM upper(x)-lower(x))) FILTER (WHERE day=%(day)s)::float8 AS seconds,
            sum(extract(epoch FROM upper(x)-lower(x))) FILTER (WHERE day<%(day)s)::float8 AS past_seconds
        FROM coverage CROSS JOIN LATERAL unnest(spans) x GROUP BY hz)
    SELECT hz,items,past,coalesce(seconds,0) AS seconds,coalesce(past_days,0) AS past_days,
        coalesce(past_seconds,0) AS past_seconds,CASE WHEN valid THEN items*3600.0/nullif(seconds,0) END AS rate,
        CASE WHEN comparable AND seconds>0 AND past_days>=2 AND past_seconds>=3600
            THEN past*3600.0/past_seconds END AS normal,count(*) OVER () AS total
    FROM totals LEFT JOIN lengths USING(hz)
    ORDER BY rate DESC NULLS LAST,items DESC,hz LIMIT 10"""

_FIRST = """WITH firsts AS (
        SELECT DISTINCT ON (kind,scheme,value) kind,scheme,value,hz,key,recording,t
        FROM viewer_derived.day_seen a WHERE {today} AND NOT EXISTS (
            SELECT FROM viewer_derived.day_seen b WHERE b.kind=a.kind AND b.scheme=a.scheme
                AND b.value=a.value AND {earlier})
        ORDER BY kind,scheme,value,t,recording),
    numbered AS (
        SELECT *,row_number() OVER (PARTITION BY kind ORDER BY t,scheme,value) AS n,
            count(*) OVER (PARTITION BY kind) AS total FROM firsts)
    SELECT * FROM numbered WHERE n<=6 ORDER BY kind,n"""


async def _first(conn: AsyncConnection, args: Row, *, local: bool) -> dict[str, Row]:
    first: dict[str, Row] = {
        k: {"total": 0, "items": []} for k in ("talkgroup", "device", "protocol", "unknown")
    }
    # day_seen keeps each recording's first instant for each subject. The
    # archive's earliest instant is independent of the worker's zone.
    query = _FIRST.format(
        today="a.t>=%(start)s AND a.t<%(end)s AND a.day BETWEEN %(first_day)s AND %(last_day)s"
        if local
        else "a.day=%(day)s",
        earlier="b.day<=a.day AND b.t<a.t" if local else "b.day<a.day",
    )
    for row in await _rows(conn, query, args):
        part = first[row["kind"]]
        part["total"] = row["total"]
        item = {"t": stamp(row["t"]), "hz": row["hz"]}
        if row["kind"] == "unknown":
            item.update(key=row["key"], rec=row["recording"].hex, group=row["value"])
        elif row["kind"] == "protocol":
            item.update(value=row["value"])
        else:
            item.update(
                value=row["value"],
                scheme=row["scheme"],
                id=str(Identity(row["scheme"], row["value"])),
            )
        part["items"].append(item)
    return first


# A rebuild replaces every member, even when no call changes group. The version
# identifies the algorithm. Compare the actual assignments, in a stable order,
# including speakers and copies but ignoring ordinals and gaps unused by the picks.
_STAMP = """md5(string_agg(md5(jsonb_build_array(call,conversation,speaker,copy_of)::text),
    '' ORDER BY call))"""


async def available(conn: AsyncConnection) -> bool:
    """Older viewer tables have day pages but no record of their grouping."""
    rows = await conn.execute("""SELECT 1 FROM pg_attribute
        WHERE attrelid=to_regclass('viewer_derived.day_page') AND attname='member_stamp'
            AND NOT attisdropped""")
    return await rows.fetchone() is not None


async def _assignments(conn: AsyncConnection) -> str:
    """The grouping used by calls starting in one day, including calls across midnight."""
    return f"""SELECT m.call,m.conversation,m.speaker,m.copy_of FROM {await _members(conn)} m
        JOIN event e ON e.id=m.call WHERE e.kind='call' AND e.t>=%(start)s AND e.t<%(end)s"""


@refresh.on_change
async def regroup(db: Database) -> None:
    """Check grouped calls independently of loads. Losing the last member counts too."""
    async with refresh.writing(db) as conn:
        if not await available(conn) or not await refresh.ready(conn):
            return
        # Start with the members and look up only their times, not the whole event table.
        await conn.execute(
            f"""WITH current AS (
                SELECT (e.t AT TIME ZONE 'Europe/London')::date AS day,{_STAMP} AS stamp
                FROM {await _members(conn)} m CROSS JOIN LATERAL (
                    SELECT t FROM event WHERE id=m.call AND kind='call' OFFSET 0) e GROUP BY 1),
            changed AS (
                SELECT p.day FROM viewer_derived.day_page p LEFT JOIN current c USING(day)
                WHERE p.due IS NULL AND p.member_stamp IS DISTINCT FROM c.stamp)
            UPDATE viewer_derived.day_page p SET due=now() FROM changed c
            WHERE p.day=c.day AND p.due IS NULL""".encode()
        )


async def conversations(
    conn: AsyncConnection, day: date, words: str = "", *, zone: ZoneInfo = ZONE
) -> tuple[list[Row], str | None]:
    """Rank by speakers and time with sound. A word search links to the matching call."""
    start, end = bounds(day, zone)
    index = ""
    hit = "true"
    if words:
        # Only a deliberate word lookup needs the local transcript index. Recheck the
        # full load and sound policy. Neither a transcript nor a path goes in the reply.
        index = """LEFT JOIN viewer_derived.search_item s ON s.recording=r.uid AND s.uid=e.uid
            AND s.event=e.id AND s.t=e.t"""
        hit = """coalesce(to_tsvector('simple',s.transcript) @@ plainto_tsquery('simple',%(words)s),false)"""
    # The stamp and the ranking must see the same snapshot. If the replica
    # commits while the page is being made, the next comparison sees the change.
    query = f"""WITH members AS MATERIALIZED ({await _assignments(conn)}),
    audible AS (
        SELECT coalesce(m.conversation,'single:'||e.id) AS id,m.speaker,
            e.event_key AS key,r.uid AS recording,e.t,e.freq_hz AS hz,
            CASE WHEN e.seconds>0 AND e.seconds<'Infinity' THEN e.seconds ELSE 0 END AS duration,
            {hit} AS hit
        FROM event e JOIN recording r ON r.id=e.recording_id JOIN call c ON c.event_id=e.id
        JOIN protocol p ON p.id=e.protocol_id LEFT JOIN members m ON m.call=e.id
        {index}
        WHERE e.kind='call' AND e.t>=%(start)s AND e.t<%(end)s AND m.copy_of IS NULL
            AND c.mp3<>'' AND p.name=ANY(%(audible)s) AND NOT {content.ENCRYPTED}),
    groups AS (
        SELECT id,count(*) AS calls,count(DISTINCT speaker) AS speakers,
            sum(duration::float8) AS seconds,
            (array_agg(key ORDER BY t,key,recording) FILTER (WHERE hit))[1] AS key,
            (array_agg(recording ORDER BY t,key,recording) FILTER (WHERE hit))[1] AS recording,
            min(t) FILTER (WHERE hit) AS t,
            (array_agg(hz ORDER BY t,key,recording) FILTER (WHERE hit))[1] AS hz
        FROM audible GROUP BY id HAVING bool_or(hit)),
    ranked AS (
        SELECT *,row_number() OVER (ORDER BY speakers DESC,seconds DESC,id) AS talk,
            row_number() OVER (ORDER BY seconds DESC,speakers DESC,id) AS length
        FROM groups)
    SELECT stamp,key,recording,t,hz,calls,speakers,seconds,talk=1 AND speakers>1 AS most,
        length=1 AND seconds>0 AS longest
    FROM (SELECT {_STAMP} AS stamp FROM members) s LEFT JOIN ranked ON true
    ORDER BY least(talk,length),length LIMIT 5"""
    found = await _rows(
        conn, query, {"start": start, "end": end, "audible": sorted(files.AUDIBLE), "words": words}
    )
    member_stamp = found[0]["stamp"]
    if found[0]["key"] is None:
        return [], member_stamp
    for row in found:
        del row["stamp"]
        row["rec"] = row.pop("recording").hex
        row["t"] = stamp(row["t"])
    return found, member_stamp


# For a different zone the stored London aggregates cannot be relabelled. Use
# the same report formulas with contributions cut at the requested midnights.
_EDGES = """(SELECT * FROM unnest(%(dates)s::date[], %(starts)s::timestamptz[],
    %(ends)s::timestamptz[]) d(day,lo,hi))"""
_OVERLAP = "r.start<hi AND (r.start>=lo OR r.start+r.seconds*interval '1 second'>lo)"
_LOCAL_SPAN = f"""SELECT r.uid AS recording,d.day,
    CASE WHEN r.rate>0 AND r.centre_hz IS NOT NULL THEN
        int8range(r.centre_hz-r.rate/2,r.centre_hz+(r.rate+1::bigint)/2) END AS band,
    CASE WHEN r.seconds>0 THEN tstzrange(greatest(lo,r.start),
        least(hi,r.start+r.seconds*interval '1 second')) END AS span
    FROM {_EDGES} d JOIN recording r ON lo<hi AND {_OVERLAP}"""
# An event can prove a recording contributed to this day, but cannot supply
# its missing duration. Only today's totals need these unmeasured spans.
_LOCAL_TOTAL_SPAN = f"""WITH captured AS MATERIALIZED (
        SELECT * FROM ({_LOCAL_SPAN}) spans WHERE day=%(day)s)
    SELECT * FROM captured
    UNION ALL SELECT r.uid,%(day)s::date,NULL::int8range,NULL::tstzrange
    FROM (SELECT DISTINCT recording_id FROM radio.event WHERE t>=%(start)s AND t<%(end)s) heard
    JOIN radio.recording r ON r.id=heard.recording_id
    WHERE NOT EXISTS (SELECT FROM captured WHERE recording=r.uid)"""
_LOCAL_COUNT_COLUMNS = (
    "(recording,day,hz,protocol,first_t,last_t,calls,messages,signals,frames,positions)"
)
_LOCAL_COUNT = f"""SELECT r.uid,(e.t AT TIME ZONE %(zone)s)::date,{_ITEM_COUNTS}
    JOIN radio.recording r ON r.id=e.recording_id WHERE e.t>=%(count_start)s AND e.t<%(end)s"""
_LOCAL_COUNT_GROUP = " GROUP BY 1,2,3,4"


def _edges(first: date, after: date, zone: ZoneInfo) -> Row:
    dates = [first + timedelta(days=i) for i in range((after - first).days)]
    edges = [bounds(date, zone) for date in dates]
    return {"dates": dates, "starts": [lo for lo, _ in edges], "ends": [hi for _, hi in edges]}


async def calendar(conn: AsyncConnection, chosen: date, zone: ZoneInfo) -> list[str]:
    month = chosen.replace(day=1)
    after = (month + timedelta(days=32)).replace(day=1)
    found = await _rows(
        conn,
        f"""SELECT day FROM {_EDGES} d WHERE lo<hi AND (
            EXISTS (SELECT FROM recording r WHERE {_OVERLAP}) OR
            EXISTS (SELECT FROM radio.event e WHERE e.t>=lo AND e.t<hi)) ORDER BY day""",
        _edges(month, after, zone),
    )
    return [row["day"].isoformat() for row in found]


async def _make(
    conn: AsyncConnection, day: date, *, zone: ZoneInfo = ZONE, words: str = ""
) -> tuple[Row, str | None] | None:
    start, end = bounds(day, zone)
    since = day - timedelta(days=HISTORY)
    args: Row = {"day": day, "since": since, "start": start, "end": end}
    local = zone != ZONE
    if local:
        args |= _edges(since, day + timedelta(days=1), zone) | {
            "zone": zone.key,
            "first_day": start.astimezone(ZONE).date(),
            "last_day": end.astimezone(ZONE).date(),
        }

    async def rows(
        sql: str, *, channel_history: bool = False, include_unmeasured: bool = False
    ) -> list[Row]:
        params = args
        if local:
            count_scope = " AND e.kind IN ('call','message','signal')" if channel_history else ""
            item_counts = _LOCAL_COUNT + count_scope + _LOCAL_COUNT_GROUP
            params = args | {"count_start": bounds(since, zone)[0] if channel_history else start}
            table_span = _LOCAL_TOTAL_SPAN if include_unmeasured else _LOCAL_SPAN
            tables = []
            for name, source in (("day_span", table_span), ("day_count", item_counts)):
                if f"viewer_derived.{name}" in sql:
                    sql = sql.replace(f"viewer_derived.{name}", name)
                    columns = _LOCAL_COUNT_COLUMNS if name == "day_count" else ""
                    tables.append(f"{name}{columns} AS ({source})")
            if tables:
                sql = f"WITH {', '.join(tables)}" + (
                    ", " + sql[5:] if sql.startswith("WITH ") else " " + sql
                )
        return await _rows(conn, sql, params)

    [page] = await rows(_TOTAL, include_unmeasured=True)
    if not page["recordings"]:
        return None
    [page["counts"]] = await rows(
        """SELECT coalesce(sum(calls),0)::bigint AS call,
        coalesce(sum(messages),0)::bigint AS message,coalesce(sum(signals),0)::bigint AS signal,
        coalesce(sum(frames),0)::bigint AS frame,coalesce(sum(positions),0)::bigint AS positions
        FROM viewer_derived.day_count WHERE day=%(day)s""",
    )
    page["bands"] = await rows(_BANDS)
    page["absent"] = await rows(_ABSENT)
    page["channels"] = await rows(
        _CHANNELS.format(span_join="LEFT JOIN" if local else "JOIN"), channel_history=True
    )
    page["first"] = await _first(conn, args, local=local)
    page["conversations"], member_stamp = await conversations(conn, day, zone=zone)
    if words:
        page["matches"], _ = await conversations(conn, day, words, zone=zone)
    page["pictures"] = await _rows(
        conn,
        """SELECT key,replace(recording::text,'-','') AS rec,
        source,count(*) OVER () AS total FROM viewer_derived.picture WHERE t>=%(start)s AND t<%(end)s
        ORDER BY t,key,recording LIMIT 4""",
        args,
    )
    extra = _extra_devices("e.t>=%(start)s AND e.t<%(end)s")
    reports = """SELECT i.scheme,i.value,h.events FROM viewer_derived.party_hour h
        JOIN viewer_derived.identity i ON i.id=h.identity
        WHERE role='device' AND hour>=%(start)s AND hour<%(end)s"""
    if local:
        # At a part-hour midnight even a single UTC aggregate can straddle the date.
        # Match the public identity used by party_hour, not each network party.
        reports = """SELECT p.scheme,p.value,1 AS events FROM event e JOIN event_party a ON a.event_id=e.id
            JOIN party p ON p.id=a.party_id WHERE a.role='device' AND e.t>=%(start)s AND e.t<%(end)s
            GROUP BY e.id,p.scheme,p.value"""
    page["devices"] = await _rows(
        conn,
        f"""WITH reports AS (
            {reports}
            UNION ALL SELECT scheme,value,1 FROM ({extra}) extra
        ) SELECT scheme,value,sum(events)::bigint AS reports,count(*) OVER () AS total
        FROM reports GROUP BY scheme,value ORDER BY reports DESC,scheme,value LIMIT 5""",
        args,
    )
    for device in page["devices"]:
        device["id"] = str(Identity(device["scheme"], device["value"]))
    return page, member_stamp


async def publish(db: Database) -> bool:
    """Take one pending date. A refresh touching it meanwhile must queue it again."""
    async with refresh.writing(db) as conn:
        if not await available(conn) or not await refresh.ready(conn):
            return False
        row = await (
            await conn.execute("""SELECT day FROM viewer_derived.day_page
            WHERE due<=now() ORDER BY due,day DESC LIMIT 1 FOR UPDATE SKIP LOCKED""")
        ).fetchone()
        if not row:
            return False
        (day,) = row
        try:
            async with conn.transaction():
                result = await _make(conn, day)
                if result:
                    page, member_stamp = result
                    start, end = bounds(day)
                    # Leave the date pending if regrouping overtook the ranking.
                    # A later commit is picked up by the independent comparison.
                    await conn.execute(
                        f"""UPDATE viewer_derived.day_page SET body=%(body)s,
                            member_stamp=%(stamp)s,built=now(),due=NULL
                        WHERE day=%(day)s AND %(stamp)s::text IS NOT DISTINCT FROM
                            (SELECT {_STAMP} FROM ({await _assignments(conn)}) members)""".encode(),
                        {
                            "day": day,
                            "body": Jsonb(page),
                            "stamp": member_stamp,
                            "start": start,
                            "end": end,
                        },
                    )
                else:
                    await conn.execute("DELETE FROM viewer_derived.day_page WHERE day=%s", (day,))
            return True
        except Error as error:
            # Keep the old page and defer only this date. Count from the end of
            # the failed build, not the start of its transaction. Dirty writes
            # keep any existing due time; a good build clears it.
            await conn.execute(
                """UPDATE viewer_derived.day_page
                SET due=clock_timestamp()+interval '5 minutes'+random()*interval '30 seconds'
                WHERE day=%s""",
                (day,),
            )
            # Let the worker report the failure only once the delay has committed.
            failure = error
    raise failure


@jobs.every(2)
async def _tick(db: Database) -> None:
    refresh.beside("day-pages", publish, db)
