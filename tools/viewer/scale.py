"""Time the viewer's queries on a full-size database of invented rows. Start this by hand.

It makes one disposable database, about 99% of it control frames, and drops it at the end. The
queries go through the viewer's own code and connection pool, so a change there is what is timed.
A miss is a warm time above the target at the 95th percentile. It is reported with its plan and
does not make the run fail, because this only measures.

With --screens, time installed first-page GETs on a mix with 80% trunked frames. Missing
pages are listed but not measured. Naming an unavailable page explicitly is an error.
Each needs a warm p95 below 1 s and no timeouts, including the cold reading. No plans for GETs.
Add --concurrent to measure during recording imports and refreshes, then again at rest.
That proof fails on a missing screen, missing overlap or a miss in either pass.
With --frame-night, check every Frames page in eight hours under load and at rest.
"""

from __future__ import annotations

import argparse
import asyncio
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from math import ceil
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from typing import Any

import httpx
import psycopg
from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo

from airsweeper import listen_conversations
from airsweeper.harvest import leases, replica
from airsweeper.viewer import ids, migrate, paging, refresh
from airsweeper.viewer.api import summary
from airsweeper.viewer.db import Database
from airsweeper.viewer.query import conversations, parse, search
from airsweeper.viewer.refresh import search_items
from tests.viewer.data import servers
from tools.viewer import scale_screens as screens

ROWS = 70_000_000
CHUNK = 500_000
DAYS = 30
GROUPS, RADIOS = 200, 20_000
LIMIT_S = 10.0  # as long as the viewer lets a statement run
WARM_BUDGET_S = 30.0

LISTS = f"""
INSERT INTO protocol(name,family) SELECT 'example-'||i,'example' FROM generate_series(1,8) i;
INSERT INTO decoder(name,version) VALUES('example','1');
INSERT INTO recording(uid,path,radio,start,seconds,centre_hz,rate)
  SELECT md5('recording '||h||r)::uuid,'/invented/'||h||'-'||r||'.iq','EX-Receiver-'||r,
    '2025-01-01Z'::timestamptz+h*interval '1 hour',3600,400000000,2400000
  FROM generate_series(0,{DAYS * 24 - 1}) h,generate_series(1,2) r ORDER BY h,r;
INSERT INTO party(scheme,value)
  SELECT 'example-group','EX-TG'||i FROM generate_series(1,{GROUPS}) i;
INSERT INTO party(scheme,value)
  SELECT 'example-radio','EX-'||i FROM generate_series(1,{RADIOS}) i;
"""

# Of 1,000 items, 990 are frames, 5 messages, 3 calls and 2 unknown signals. Frames sit on 40
# control channels, the rest on 1,000 others. A low group number is much busier than a high one.
# One item in 100,000 is strong, so a search for those has far to look.
# Screen mix per 1,000: 800 DMR frames, 140 other frames, 20 sensors, 10 APRS packets,
# one picture, 24 pager messages, three DMR calls and two signals.
FILL = f"""
CREATE TEMP TABLE part AS SELECT i,
  '2025-01-01Z'::timestamptz+interval '1 second'*(CASE
    WHEN %(night)s=0 THEN {DAYS * 86400}.0*(i-1)/%(rows)s
    WHEN i<=%(night)s THEN 28800.0*(i-1)/%(night)s
    ELSE 28800+{DAYS * 86400 - 28800}.0*(i-1-%(night)s)/(%(rows)s-%(night)s) END) t,
  (CASE WHEN a<990 AND (NOT %(screens)s OR a<971) THEN 'frame'
    WHEN a<995 THEN 'message' WHEN a<998 THEN 'call'
    ELSE 'signal' END)::event_kind kind,
  CASE WHEN NOT %(screens)s OR a>=998 THEN 1+c%%8
    WHEN a<800 OR a>=995 THEN 9 WHEN a<940 THEN 1+c%%8 WHEN a<960 THEN 10
    WHEN a<970 THEN 11 WHEN a=970 THEN 12 ELSE 13 END protocol,
  a,b,c,encode(sha256(int8send(i)),'hex') key,1+floor({GROUPS}*power(c/1e6,3))::int who
  FROM (SELECT i,abs(hashint8extended(i,1)%%1000) a,abs(hashint8extended(i,2)%%1000000) b,
    abs(hashint8extended(i,3)%%1000000) c FROM generate_series(%(first)s,%(last)s) i) x;
INSERT INTO event(id,t,sample_start,freq_hz,uid,event_key_bytes,recording_id,seconds,bandwidth_hz,snr_db,
    level_db,protocol_id,decoder_id,kind,checked,encrypted,frame_type,fields,raw)
  OVERRIDING SYSTEM VALUE
  SELECT i,t,(extract(epoch FROM t-date_trunc('hour',t))*2400000)::bigint,
    400000000+12500*(CASE WHEN kind='frame' THEN b%%40 ELSE 40+b%%1000 END),left(key,32)::uuid,decode(key,'hex'),
    1+2*floor(extract(epoch FROM t-'2025-01-01Z')/3600)::int+b%%2,
    CASE WHEN kind='call' THEN 1+c%%12 END,12500,CASE WHEN b=0 THEN 35 WHEN b%%100000=0 THEN 31
      ELSE 3+b%%20 END,-60-c%%40,protocol,CASE WHEN protocol=12 THEN 2 ELSE 1 END,kind,
    (CASE WHEN kind IN ('call','signal') OR c%%50=1 THEN 'none' WHEN c%%50=0 THEN 'failed'
      ELSE 'passed' END)::check_state,kind='call' AND b%%10=0,
    CASE WHEN kind='frame' THEN 'control-'||b%%12 END,
    CASE WHEN protocol=12 THEN {screens.PICTURE} ELSE
      jsonb_build_object('mode','example','slot',1+b%%2,'colour',b%%16,
        'decoded',jsonb_build_object('type','control','opcode',c%%5000)) END,
    CASE WHEN kind='frame' AND b%%3>0 THEN decode(left(key,24),'hex') END FROM part;
INSERT INTO event_party SELECT i,who,'group',t FROM part WHERE NOT %(screens)s OR protocol=9;
INSERT INTO event_party SELECT i,{GROUPS}+1+b%%{RADIOS},'sender',t FROM part
  WHERE kind IN ('message','call') OR (protocol=9 AND b%%100=0);
INSERT INTO document(event_id,t,freq_hz,protocol_id,text,text_hash)
  SELECT i,t,400000000+12500*(40+b%%1000),protocol,body,md5(body)::uuid FROM (SELECT *,
    'Test '||i||': bring the '||(ARRAY['blue kettle','paper boat','spare ladder','wool hat'])[1+b%%4]
    ||' to EX-Hall '||c%%500 body FROM part WHERE kind='message') x;
INSERT INTO call(event_id,status,slot,colour,audio_seconds,observed_encrypted,observed_available,restricted)
  SELECT i,'ok',1+b%%2,b%%16,1+c%%12,false,false,false FROM part WHERE kind='call';
INSERT INTO document(event_id,part,t,freq_hz,protocol_id,text,text_hash)
  SELECT i,'transcript',t,400000000+12500*(40+b%%1000),1+c%%8,body,md5(body)::uuid FROM (SELECT *,
    'Call '||i||': the lantern is at EX-Mill '||c%%500 body FROM part WHERE kind='call' AND b%%10 IN (1,2,3)) x;
INSERT INTO signal_shape(event_id,modulation,symbol_rate) SELECT i,'fsk',1200 FROM part
  WHERE kind='signal';
"""

FINISH = """
SELECT setval(pg_get_serial_sequence('event','id'),(SELECT max(id) FROM event));
INSERT INTO activity_hour SELECT date_trunc('hour',t),protocol_id,(freq_hz/1000000)::smallint,kind,
  count(*),coalesce(sum(seconds),0) FROM event GROUP BY 1,2,3,4;
INSERT INTO recording_activity SELECT recording_id,date_trunc('hour',t),freq_hz,protocol_id,kind,
  encrypted,checked,count(*),coalesce(sum(seconds),0),min(t),max(t),max(snr_db)
  FROM event GROUP BY 1,2,3,4,5,6,7;
INSERT INTO burst_activity SELECT recording_id,hour,freq_hz,20,1,1,4 FROM recording_activity
  GROUP BY 1,2,3;
INSERT INTO batch SELECT recording_id,1,'example',now(),sum(events) FROM recording_activity GROUP BY 1;
"""

# The calls in turn, whatever their channel, because only the shape counts here: most conversations
# have one call, some have up to 40, and one in 2,000 has 1,000. Every ninth call is a copy.
CONVERSATIONS = """
DELETE FROM conversations;
CREATE TEMP TABLE member AS WITH size AS (SELECT n,CASE WHEN n%2000=7 THEN 1000 WHEN n%5=0 THEN 2+n%39
      ELSE 1 END AS calls FROM generate_series(1,400000) n),
    slot AS (SELECT n,k,row_number() OVER (ORDER BY n,k) AS place FROM size,generate_series(1,calls) k)
  SELECT s.n,s.k,c.* FROM slot s JOIN (SELECT id,event_key,t,seconds,row_number() OVER (ORDER BY t,event_key) AS place
    FROM event WHERE kind='call') c USING(place);
INSERT INTO conversations SELECT 'example '||n,3,'group',1,min(t),max(t+seconds*interval '1 second') FROM member GROUP BY n;
INSERT INTO conversation_members SELECT 'example '||n,k-1,id,
  CASE WHEN k%9=0 THEN lag(id) OVER (PARTITION BY n ORDER BY k) END,'EX-'||id%6,1 FROM member;
DROP TABLE member;
"""


@dataclass(frozen=True)
class Query:
    target_ms: int
    run: Callable[[AsyncConnection], Awaitable[Any]]


def _list(target_ms: int, where: Any = "TRUE", **params: Any) -> Query:
    """One page of 100 items, as a screen asks for it."""
    return Query(target_ms, partial(paging.page, where=where, params=params))


def _who(extra: str = "") -> str:
    return f"""EXISTS(SELECT FROM event_party x WHERE x.event_id=e.id AND x.party_id=
        (SELECT id FROM party WHERE scheme=%(scheme)s AND value=%(value)s)){extra}"""


async def _deep(conn: AsyncConnection) -> None:
    await paging.page(conn, _places["page 200"])


async def _key(conn: AsyncConnection) -> None:
    assert (await ids.find(conn, _places["key"]))["items"]


async def _arrivals(conn: AsyncConnection) -> None:
    assert (await paging.arrivals(conn, _places["marker"]))["count"] >= paging.COUNTED


async def _activity(conn: AsyncConnection) -> None:
    await (
        await conn.execute("SELECT hour,kind,sum(events) FROM activity_hour GROUP BY 1,2")
    ).fetchall()


def _search(typed: str, *, place: str = "", target_ms: int = 1000) -> Query:
    """One page of the search service: its first, or the one after a place found before."""

    async def run(conn: AsyncConnection) -> None:
        after = _places[f"{place} of {typed}"] if place else None
        found = await search.page(conn, parse(typed)[0], after)
        assert found["items"] or found["complete"] or found["searched_back_to"]

    return Query(target_ms, run)


def _count(typed: str, *, routine: bool = False) -> Query:
    async def run(conn: AsyncConnection) -> None:
        await search.count(conn, parse(typed)[0], routine=routine)

    return Query(1000, run)


def _talk(typed: str, *, place: str = "") -> Query:
    """One page of conversations, as the calls screen asks for it."""

    async def run(conn: AsyncConnection) -> None:
        after = _places[f"{place} of conversations {typed}"] if place else None
        found = await conversations.page(conn, parse(typed)[0], after)
        assert found["items"] or found["complete"] or found["searched_back_to"]

    return Query(1000, run)


def _talks(typed: str) -> Query:
    async def run(conn: AsyncConnection) -> None:
        await conversations.count(conn, parse(typed)[0])

    return Query(1000, run)


async def _new_talk(conn: AsyncConnection) -> None:
    assert (await conversations.arrivals(conn, parse("")[0], _places["marker"]))["count"]


async def _uses(conn: AsyncConnection) -> None:
    assert (await search.identities(conn, parse("id:EX-TG1")[0]))["identities"]


DAY = datetime(2025, 1, 20, tzinfo=UTC), datetime(2025, 1, 21, tzinfo=UTC)


def _summary(target_ms: int, work: Callable[..., Awaitable[Any]], *values: Any) -> Query:
    async def run(conn: AsyncConnection) -> None:
        assert await work(conn, *values)

    return Query(target_ms, run)


# Places inside the list, found once before the timing starts.
_places: dict[str, str] = {}

# To time another query, add it here with its target.
QUERIES: dict[str, Query] = {
    "newest": _list(50),
    "newest, page 200": Query(50, _deep),
    "one type": _list(50, "e.protocol_id=(SELECT id FROM protocol WHERE name='example-3')"),
    "calls": _list(100, "e.kind='call'"),
    "messages": _list(100, "e.kind='message'"),
    "failed messages": _list(100, "e.kind='message' AND e.checked='failed'"),
    "unknown signals": _list(100, "e.kind='signal'"),
    "encrypted": _list(100, "e.encrypted"),
    "one frequency": _list(100, "e.freq_hz=%(hz)s", hz=400_000_000 + 12_500 * 500),
    "a band": _list(
        500, "e.freq_hz>=%(low)s AND e.freq_hz<%(high)s", low=402_000_000, high=403_000_000
    ),
    "strength 30 dB or more": _list(300, "e.snr_db>=30"),
    "busy identity": _list(100, _who(), scheme="example-group", value="EX-TG1"),
    "quiet identity": _list(100, _who(), scheme="example-radio", value="EX-101"),
    "identity, calls only": _list(
        500, _who(" AND e.kind='call'"), scheme="example-group", value="EX-TG150"
    ),
    "words": _list(
        200, "e.id IN (SELECT event_id FROM document WHERE text @@@ %(words)s)", words="kettle"
    ),
    "decoder field": _list(800, "e.fields @> %(part)s::jsonb", part='{"decoded":{"opcode":4321}}'),
    "item by key": Query(100, _key),
    "new arrivals": Query(300, _arrivals),
    "activity by hour": Query(300, _activity),
    "filter counts, one day": _summary(300, summary.counts, DAY),
    "who talks to whom, one day": _summary(300, summary.pairs, DAY),
    "identities, one day": _summary(300, summary.identities, DAY),
    "channels": _summary(300, summary.channels),
    "age of a summary": _summary(300, refresh.status, "parties"),
    # The search service, which gives up looking after 0.8 s and says how far it got.
    "search: everything": _search(""),
    "search: everything, page 2": _search("", place="page 2"),
    "search: everything, page 200": _search("", place="page 200"),
    "search: with routine frames": _search("routine:yes"),
    "search: words": _search("kettle"),
    "search: words, page 2": _search("kettle", place="page 2"),
    "search: words, page 200": _search("kettle", place="page 200"),
    "search: a phrase in one type": _search('"blue kettle" type:example-3'),
    "search: a call sign": _search("EX-TG1"),
    "search: busy identity": _search("id:EX-TG1"),
    "search: busy identity with frames": _search("id:EX-TG1 routine:yes"),
    "search: busy identity with frames, page 200": _search(
        "id:EX-TG1 routine:yes", place="page 200"
    ),
    "search: identity, calls only": _search("id:EX-TG150 kind:call"),
    "search: quiet identity": _search("id:EX-101 routine:yes"),
    "search: one frequency": _search(f"freq:{400_000_000 + 12_500 * 500}"),
    "search: a band": _search("freq:402..403"),
    "search: one type": _search("type:example-3"),
    "search: failed messages": _search("kind:message check:failed"),
    "search: encrypted": _search("encrypted:yes"),
    "search: strength 30 dB or more": _search("snr>=30 routine:yes"),
    "search: decoder field": _search("opcode:4321 routine:yes"),
    "search: nothing fits": _search("width>1MHz"),
    "search: nothing fits, frames too": _search("width>1MHz routine:yes"),
    "search: many tagged items": _search("tag:many"),
    "search: a word in many edits": _search("many"),
    "count: everything": _count(""),
    "count: routine frames left out": _count("", routine=True),
    "count: words": _count("kettle"),
    "count: busy identity": _count("id:EX-TG1"),
    "count: its routine frames": _count("id:EX-TG1", routine=True),
    "count: a band": _count("freq:402..403 routine:yes"),
    "count: nothing fits, frames too": _count("width>1MHz routine:yes"),
    "identity by role and kind": Query(1000, _uses),
    # Conversations, which stop looking after 0.8 s too.
    "conversations: everything": _talk(""),
    "conversations: everything, page 2": _talk("", place="page 2"),
    "conversations: everything, page 200": _talk("", place="page 200"),
    "conversations: words": _talk("lantern"),
    "conversations: words, page 200": _talk("lantern", place="page 200"),
    "conversations: rare words": _talk('"EX-Mill 321"'),
    "conversations: busy group": _talk("id:EX-TG1"),
    "conversations: quiet radio": _talk("id:EX-101"),
    "conversations: encrypted": _talk("encrypted:yes"),
    "conversations: one frequency": _talk(f"freq:{400_000_000 + 12_500 * 500}"),
    "conversations: slot and colour": _talk("slot:1 colour:4"),
    "conversations: nothing fits": _talk("width>1MHz"),
    "conversations: count": _talks(""),
    "conversations: count of words": _talks("lantern"),
    "conversations: new calls": Query(1000, _new_talk),
}


def prepare(pg: psycopg.Connection) -> list[tuple[str, bytes]]:
    """Make the tables and the short lists. Returns the big tables' indexes, which it drops."""
    pg.execute(leases.SCHEMA, prepare=False)
    replica.initialise(pg)
    pg.execute("SET search_path=radio,public")
    indexes = pg.execute("""SELECT x.indexrelid::regclass::text,pg_get_indexdef(x.indexrelid)
        FROM pg_index x JOIN pg_class c ON c.oid=x.indrelid
        WHERE c.relnamespace='radio'::regnamespace AND c.relname IN
          ('event','event_party','document','call','signal_shape')
        AND NOT EXISTS(SELECT FROM pg_constraint WHERE conindid=x.indexrelid)""").fetchall()
    for name, _ in indexes:
        pg.execute(f"DROP INDEX {name}".encode())
    pg.execute(LISTS, prepare=False)
    return [(name, definition.encode()) for name, definition in indexes]


def fill(dsn: str, rows: int, first: int, *, mixed: bool = False, night: int = 0) -> None:
    """Add one chunk of a database that will have this many rows."""
    with servers.connect(dsn) as pg:
        pg.execute("SET search_path=radio,public")
        # Keep the event router and frame projections active, as in the loader.
        cursor = psycopg.ClientCursor(pg)  # many statements with values in one go
        last = min(first + CHUNK - 1, rows)
        params = {"rows": rows, "first": first, "last": last, "screens": mixed, "night": night}
        cursor.execute(FILL + (screens.DETAIL if mixed else "") + "DROP TABLE part;", params)


def verify(pg: psycopg.Connection) -> None:
    """Check the time bounds as well as the links the viewer relies on."""
    faults = {
        "items lie outside their recording": """SELECT count(*) FROM event e WHERE NOT EXISTS(
            SELECT FROM recording r WHERE r.id=e.recording_id
              AND e.t>=r.start AND e.t<r.start+r.seconds*interval '1 second')""",
        "items have no type or decoder": """SELECT count(*) FROM event e
            LEFT JOIN protocol p ON p.id=e.protocol_id LEFT JOIN decoder d ON d.id=e.decoder_id
            WHERE p.id IS NULL OR d.id IS NULL""",
        "identity links lead nowhere": """SELECT count(*) FROM event_party x
            WHERE NOT EXISTS(SELECT FROM party p WHERE p.id=x.party_id)""",
    }
    for text, query in faults.items():
        [(count,)] = pg.execute(query.encode()).fetchall()
        assert not count, f"{count:,} {text}"


def build(dsn: str, rows: int, workers: int, *, mixed: bool = False, night: int = 0) -> int:
    """Build the search copy. Return the number of trunked frames for the screen checks."""
    begun = time.monotonic()

    def note(text: str) -> None:
        print(f"{time.monotonic() - begun:7.0f} s  {text}", flush=True)

    with servers.connect(dsn) as pg:
        indexes = prepare(pg)
        if mixed:
            pg.execute(screens.LISTS, prepare=False)
        # Each writer materialises half a million rows and their side tables at once.
        with ThreadPoolExecutor(min(4, workers) if mixed else workers) as pool:
            for done, _ in enumerate(
                pool.map(
                    partial(fill, dsn, rows, mixed=mixed, night=night), range(1, rows + 1, CHUNK)
                ),
                1,
            ):
                if done % 20 == 0:
                    note(f"{min(done * CHUNK, rows):,} rows")
        pg.execute("SET maintenance_work_mem='2GB'")
        pg.execute(f"SET max_parallel_maintenance_workers={max(0, workers - 1)}".encode())
        for name, definition in indexes:
            pg.execute(definition)
            note(f"index {name}")
        pg.execute(FINISH, prepare=False)
        with pg.transaction():
            listen_conversations.rebuild(pg, replica=True)
            pg.execute(CONVERSATIONS, prepare=False)
        note("conversations")
        verify(pg)
        frames = screens.verify(pg, rows) if mixed else 0
        pg.execute("VACUUM (ANALYZE)")
        pg.execute("CHECKPOINT")
        pg.execute("CREATE EXTENSION pg_buffercache SCHEMA public")
        size = pg.execute("""SELECT pg_size_pretty(pg_database_size(current_database())),
            (SELECT count(*) FROM event),
            (SELECT 100.0*count(*) FILTER (WHERE kind='frame')/count(*) FROM event)""").fetchone()
        assert size
        note(f"ready: {size[1]:,} rows, {size[2]:.1f}% frames, {size[0]}")
        return frames


EDITED = """
INSERT INTO viewer.tag(name) VALUES('many');
INSERT INTO viewer.item(key,recording,kind,protocol,freq_hz,t,sample,event,alone)
  SELECT e.event_key,r.uid,e.kind::text,'example',e.freq_hz,e.t,e.sample_start,e.id,true
  FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
  WHERE e.kind='call' ORDER BY e.t DESC LIMIT 20000;
INSERT INTO viewer.edit(item,kind,subject,source,value)
  SELECT i.id,'tag',t.id::text,'hand','true' FROM viewer.item i,viewer.tag t;
INSERT INTO viewer.item(key,recording,kind,protocol,freq_hz,t,sample,event,alone)
  SELECT e.event_key,r.uid,e.kind::text,'example',e.freq_hz,e.t,e.sample_start,e.id,true
  FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
  WHERE e.kind='frame' ORDER BY e.t DESC LIMIT 5000;
INSERT INTO viewer.edit(item,kind,subject,source,value)
  SELECT id,'note','','hand',to_jsonb('Invented note '||id||' about a frame') FROM viewer.item WHERE kind='frame';
"""


async def summarise(dsn: str, *, mixed: bool = False) -> None:
    """Make the viewer's own tables through its own code, and time what the worker does later."""
    db = Database(dsn, dsn)
    await db.open()

    async def timed(text: str, work: Callable[[], Awaitable[Any]]) -> None:
        begun = time.monotonic()
        await work()
        print(f"{time.monotonic() - begun:9.2f} s  {text}", flush=True)
        if mixed:
            with servers.connect(dsn) as pg:
                screens.check_summaries(pg)

    async def again() -> None:
        assert await refresh.refresh(db, 3600)

    async def loaded() -> None:
        async with db.edit() as conn:
            await conn.execute(
                "UPDATE radio.batch SET copied=now()+interval '1 s' WHERE recording_id=1"
            )
        await again()

    async def renamed() -> None:
        async with db.edit() as conn:
            await conn.execute(
                """UPDATE viewer_derived.identity SET name='Example name',
                    rename_below=(SELECT max(id)+1 FROM viewer_derived.search_item)
                WHERE scheme='example-group' AND value='EX-TG1'"""
            )
        await search_items._follow_edits(db)

    try:
        await timed("all summaries made", again)
        await timed("nothing new", again)
        await timed("one recording loaded again", loaded)
        await timed("nothing new", again)
        if not mixed:
            await timed("the busiest identity gets a name", renamed)
        await timed("transcripts compared", lambda: search_items.transcripts(db))
    finally:
        await db.close()
    with servers.connect(dsn) as pg:
        for table in (
            "search_item",
            "identity_hour",
            "met_hour",
            "trunked_hour",
            "trunked_total",
            "channel",
        ):
            row = pg.execute(
                f"""SELECT count(*),pg_size_pretty(pg_total_relation_size('viewer_derived.{table}'))
                FROM viewer_derived.{table}""".encode()
            ).fetchone()
            assert row
            print(f"{row[0]:12,} rows in {table}, {row[1]}")
        pg.execute("VACUUM (ANALYZE)")


def cool(container: str, dsn: str) -> None:
    """Empty PostgreSQL's memory and the machine's file cache of this database, and of no other."""
    with servers.connect(dsn) as pg:
        pg.execute("CHECKPOINT")
        pg.execute("SELECT pg_buffercache_evict_all()")
    # xargs passes on a failure, which find -exec would not. PostgreSQL may replace its init file.
    each = "xargs -0 -I@ dd if=@ iflag=nocache count=0 status=none"
    drop = f'find "$PGDATA/base" -type f ! -name pg_internal.init -print0 | {each}'
    servers.docker("exec", container, "sh", "-c", drop)


async def _time(db: Database, query: Query) -> float | None:
    """Milliseconds, or None when the viewer would have given up."""
    async with db.read(LIMIT_S) as conn:
        begun = time.perf_counter()
        try:
            await query.run(conn)
        except psycopg.errors.QueryCanceled:
            return None
        return (time.perf_counter() - begun) * 1000


async def _plan(dsn: str, query: Query) -> str:
    """The plans of every statement in it, from one more run with a longer limit."""
    options = {
        "session_preload_libraries": "auto_explain",
        "auto_explain.log_min_duration": 0,
        "auto_explain.log_analyze": "on",
        "auto_explain.log_buffers": "on",
        "client_min_messages": "log",
    }
    said = " ".join(f"-c {name}={value}" for name, value in options.items())
    db = Database(make_conninfo(dsn, options=said))
    plans: list[str] = []
    await db.open()
    try:
        async with db.read(120) as conn:
            conn.add_notice_handler(lambda notice: plans.append(notice.message_primary or ""))
            await query.run(conn)
    except psycopg.errors.QueryCanceled:
        plans.append("It did not finish in 120 s, so there is no plan with times.")
    finally:
        await db.close()
    return "\n".join(plan for plan in plans if "set_config('statement_timeout'" not in plan)


async def _find_places(dsn: str) -> None:
    db = Database(dsn)
    await db.open()
    try:
        async with db.read(60) as conn:
            page = await paging.page(conn)
            _places["key"] = page.items[-1]["key"]
            # As if the list had been opened before the last loads, with more to count than is shown.
            row = await (await conn.execute("SELECT max(id) FROM event")).fetchone()
            assert row
            _places["marker"] = paging._seal(paging._Place(row[0] - 2 * paging.COUNTED))
            for _ in range(198):
                page = await paging.page(conn, page.after)
            assert page.after, "too few rows for 200 pages"
            _places["page 200"] = page.after
            for typed in ("", "kettle", "id:EX-TG1 routine:yes"):
                after = None
                for number in range(2, 201):
                    found = await search.page(conn, parse(typed)[0], after, seconds=60)
                    after = found["after"]
                    if not after:
                        break  # a small run has fewer pages, and times the last one
                    for name in ("page 2", "page 200") if number == 2 else ("page 200",):
                        _places[f"{name} of {typed}"] = after
            for typed in ("", "lantern"):
                after = None
                for number in range(2, 201):
                    found = await conversations.page(conn, parse(typed)[0], after, seconds=60)
                    after = found["after"]
                    if not after:
                        break
                    for name in ("page 2", "page 200") if number == 2 else ("page 200",):
                        _places[f"{name} of conversations {typed}"] = after
    finally:
        await db.close()


def high(times: list[float]) -> float:
    """The 95th percentile by nearest rank."""
    return sorted(times)[ceil(len(times) * 0.95) - 1]


async def measure(container: str, dsn: str, chosen: list[str], repeat: int) -> list[str]:
    """Print a line for each query. Returns the names that missed."""
    await _find_places(dsn)
    show = lambda ms: f"{'over ' + str(round(LIMIT_S)) + ' s' if ms is None else f'{ms:.1f}':>10}"
    print(f"\n{'milliseconds':46}{'target':>8}{'cold':>10}{'warm':>10}{'warm 95%':>10}")
    missed = []
    for name in chosen:
        query = QUERIES[name]
        cool(container, dsn)
        db = Database(dsn)
        await db.open()
        try:
            await db.check()  # opens the connection, so that it is not timed
            cold = await _time(db, query)
            warm: list[float | None] = []
            end = time.monotonic() + WARM_BUDGET_S
            while len(warm) < repeat and (not warm or time.monotonic() < end):
                warm.append(await _time(db, query))
        finally:
            await db.close()
        times = [float("inf") if ms is None else ms for ms in warm]
        most = high(times)
        shown = [show(None if ms == float("inf") else ms) for ms in (median(times), most)]
        miss = most > query.target_ms
        mark = "  MISS" if miss else ""
        if len(warm) < repeat:
            mark += f"  (only {len(warm)} warm runs in {round(WARM_BUDGET_S)} s)"
        print(f"{name:46}{query.target_ms:8}{show(cold)}{''.join(shown)}{mark}", flush=True)
        if miss:
            missed.append(name)
    return missed


def measure_screens(
    container: str,
    dsn: str,
    chosen: list[str],
    repeat: int,
    frames: int,
    load: screens.Load | None = None,
) -> list[str]:
    """Run one endpoint at a time, with a fresh app and cold database for each first GET."""
    with servers.connect(dsn) as pg:
        [(uid,)] = pg.execute("SELECT uid FROM radio.recording ORDER BY id LIMIT 1").fetchall()
    missed = []
    print(f"\n{'milliseconds':20}{'target':>10}{'cold':>10}{'warm':>10}{'warm 95%':>10}{'runs':>8}")
    for name in chosen:
        cool(container, dsn)
        try:
            with screens.client(dsn) as viewer:
                viewer.get("/readyz").raise_for_status()
                with load.during(dsn, name, repeat=repeat) if load else nullcontext() as gets:
                    read = partial(screens.read, viewer, name, uid.hex, frames, gets)
                    cold = read()
                    if load and gets is not None:
                        load.cold_requests = len(gets)
                    warm = []
                    end = time.monotonic() + WARM_BUDGET_S
                    while len(warm) < repeat and (not warm or time.monotonic() < end):
                        if load:
                            load.wait_for_warm(len(warm), repeat, end)
                        warm.append(read())
        except (AssertionError, TimeoutError, httpx.HTTPStatusError) as error:
            # HTTPStatusError includes the full URL, which can hold a cursor.
            reason = (
                f"HTTP {error.response.status_code}"
                if isinstance(error, httpx.HTTPStatusError)
                else str(error)
            )
            print(f"{name}:  MISS {reason}", flush=True)
            missed.append(name)
            continue
        most = high(warm)
        timeouts = [cold, *warm].count(float("inf"))
        miss = timeouts or most >= 1000 or len(warm) < repeat
        if miss:
            missed.append(name)
        shown = "".join(
            f"{ms:10.1f}" if ms != float("inf") else "   timeout"
            for ms in (cold, median(warm), most)
        )
        print(
            f"{name:20}{'<1000':>10}{shown}{len(warm):8}"
            + ("  MISS" if miss else "")
            + (f"  {timeouts} timeout(s)" if timeouts else ""),
            flush=True,
        )
    return missed


def main() -> None:
    parser = argparse.ArgumentParser(prog="just viewer-scale", description=__doc__)
    parser.add_argument("query", nargs="*", help=f"one of: {'; '.join(QUERIES)}. All without one")
    parser.add_argument(
        "--screens", action="store_true", help=f"first pages: {', '.join(screens.PAGES)}"
    )
    parser.add_argument(
        "--concurrent", action="store_true", help="prove screens during and after loads"
    )
    parser.add_argument("--frame-night", action="store_true", help="walk every Frames page twice")
    parser.add_argument("--rows", type=int, default=ROWS)
    parser.add_argument("--cpus", type=int, default=2, help="for the database and for filling it")
    parser.add_argument("--memory", type=int, default=16, metavar="GB", help="for the database")
    parser.add_argument("--repeat", type=int, default=20, help="warm runs of each query")
    options = parser.parse_args()
    if options.frame_night:
        if options.query or options.concurrent or options.screens or options.rows < CHUNK:
            parser.error("use --frame-night alone with at least 500000 rows")
        options.screens = True
        options.query = ["frame-list"]
    if options.concurrent and not options.screens:
        parser.error("--concurrent requires --screens")
    available = screens.PAGES if options.screens else QUERIES
    chosen = options.query or list(available)
    if options.repeat < 1 or options.cpus < 1:
        parser.error("give at least one warm run and one processor")
    if unknown := set(chosen) - set(available):
        parser.error(f"no query called {', '.join(sorted(unknown))}")
    if options.screens and (missing := screens.missing(chosen)):
        message = f"screen routes not installed: {', '.join(missing)}"
        if options.concurrent or options.query or len(missing) == len(chosen):
            parser.error(message)
        print(f"Not measured, {message}", flush=True)
        chosen = [name for name in chosen if name not in missing]
    if options.rows < 25_000:
        parser.error("the fixture needs at least 25,000 rows")
    limits = (f"--cpus={options.cpus}", f"--memory={options.memory}g", "--shm-size=8g")
    settings = {
        "shared_buffers": f"{max(1, options.memory // 4)}GB",
        "effective_cache_size": f"{max(1, options.memory * 3 // 4)}GB",
        "max_wal_size": "32GB",
        "max_parallel_workers": options.cpus,
        "random_page_cost": 1.1,
        "fsync": "off",  # the database is thrown away
    }
    flags = [text for name, value in settings.items() for text in ("-c", f"{name}={value}")]
    print(f"{options.rows:,} rows, {options.cpus} processors, {options.memory} GB of memory")
    with servers.paradedb(*limits, settings=("postgres", *flags)) as (container, dsn):
        # Keep the small run dense too, with some history outside the night.
        night = min(options.rows * 9 // 10, ROWS // (DAYS * 3)) if options.frame_night else 0
        frames = build(dsn, options.rows, options.cpus, mixed=options.screens, night=night)
        with servers.connect(dsn) as pg, pg.transaction():
            for group in migrate.SCHEMAS:
                migrate.apply(pg, group)
            pg.execute(EDITED, prepare=False)
            if options.screens:
                pg.execute(screens.HISTORY, prepare=False)
        if options.frame_night:
            # The items route reads the source rows, not the worker's hourly counts.
            with TemporaryDirectory() as folder:
                screens.frame_night(dsn, screens.Load(Path(folder)), night)
            return
        asyncio.run(summarise(dsn, mixed=options.screens))
        during: list[str] = []
        if options.concurrent:
            print("\nDuring recording imports and refreshes", flush=True)
            with TemporaryDirectory() as folder:
                during = measure_screens(
                    container, dsn, chosen, options.repeat, frames, screens.Load(Path(folder))
                )
            print(f"\n{len(during)} of {len(chosen)} queries missed during load")
            print("\nAfter loads", flush=True)
        if options.screens:
            missed = measure_screens(container, dsn, chosen, options.repeat, frames)
        else:
            missed = asyncio.run(measure(container, dsn, chosen, options.repeat))
            for name in missed:
                print(f"\n--- {name}\n{asyncio.run(_plan(dsn, QUERIES[name]))}")
    print(f"\n{len(missed)} of {len(chosen)} queries missed their target")
    if options.concurrent and (during or missed):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
