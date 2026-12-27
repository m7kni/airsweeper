"""Keep the summaries in step with the search copy, one recording at a time.

To add a summary, add one file to this folder with a function marked @step or @whole. The worker
finds it, runs it for everything that is loaded already, and then after each load.

A refresh only reads the search copy, in short transactions. It never takes the loaders' lock and
holds no lock that a load needs. A load may therefore commit in the middle of a refresh. The stamp
of the recording is then another one, and that refresh is thrown away and done again.
"""

from __future__ import annotations

import asyncio
import pkgutil
import sys
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from importlib import import_module
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection

from airsweeper.harvest.evidence import LOADER
from airsweeper.viewer import jobs
from airsweeper.viewer.db import Database
from airsweeper.viewer.edits import store
from airsweeper.viewer.paging import stamp as written

_LOCK = 319000403
_SEARCH = 319000404
_SECONDS = 60  # for one statement of one recording
_BUDGET = 10  # then bring the steps over all recordings up to date
_PAUSE = 30  # between two runs of a step over all recordings, while loading goes on

Rebuild = Callable[[AsyncConnection, UUID], Awaitable[None]]
Whole = Callable[[AsyncConnection], Awaitable[None]]
_STEPS: dict[str, Rebuild] = {}
_WHOLE: dict[str, Whole] = {}


def step(name: str) -> Callable[[Rebuild], Rebuild]:
    """Mark a function that replaces every row of one recording.

    It is also called for a recording that has gone, and must then only remove its rows. Every
    identity of the recording has its row in "identity" by then. Change the name when the rows get
    another meaning, so that all of them are made again.
    """

    def add(rebuild: Rebuild) -> Rebuild:
        _STEPS[name] = rebuild
        return rebuild

    return add


def whole(name: str) -> Callable[[Whole], Whole]:
    """Mark a function that brings a small table over all recordings up to date in one statement."""

    def add(rebuild: Whole) -> Whole:
        _WHOLE[name] = rebuild
        return rebuild

    return add


def discover() -> None:
    for module in pkgutil.iter_modules(__path__):
        import_module(f"{__name__}.{module.name}")


async def existing(conn: AsyncConnection, *tables: str) -> set[str]:
    """Which of these tables there are. An older or plain search copy has fewer.

    One that is there but may not be read is an error later on, and not a count of nothing.
    """
    rows = await conn.execute(
        "SELECT name FROM unnest(%s::text[]) name WHERE to_regclass(name) IS NOT NULL",
        (list(tables),),
    )
    return {name async for (name,) in rows}


@asynccontextmanager
async def writing(db: Database) -> AsyncGenerator[AsyncConnection]:
    """One transaction of a refresh."""
    async with db.edit(_SECONDS) as conn:
        # Compiling took most of the time of these many short statements.
        await conn.execute("SET LOCAL jit=off")
        yield conn


async def ready(conn: AsyncConnection) -> bool:
    return bool(await existing(conn, "viewer_derived.loaded")) and await store.copy_there(conn)


async def _stamps(conn: AsyncConnection) -> str:
    """SQL for each recording and what identifies its present load.

    Every loader writes new rows in "batch" whenever it changes the items of a recording.
    """
    source = ""
    if await existing(conn, "radio.harvest_source"):
        # As JSON, because an older copy has no "loader" column.
        source = ",(SELECT to_jsonb(h)::text FROM radio.harvest_source h WHERE h.recording_id=r.id)"
    return f"""SELECT r.uid AS recording,r.start,md5(concat_ws('|',r.id,
        (SELECT string_agg(concat_ws(':',b.decoder_id,b.rows,extract(epoch FROM b.copied)),','
            ORDER BY b.decoder_id) FROM radio.batch b WHERE b.recording_id=r.id){source})) AS stamp
        FROM radio.recording r"""


async def _value(conn: AsyncConnection, query: str, values: Any = ()) -> Any:
    row = await (await conn.execute(query.encode(), values)).fetchone()
    return row[0] if row else None


async def _stamp(conn: AsyncConnection, recording: UUID) -> str | None:
    query = f"SELECT stamp FROM ({await _stamps(conn)}) s WHERE recording=%s"
    return await _value(conn, query, (recording,))


async def _all(conn: AsyncConnection) -> str:
    query = f"SELECT md5(coalesce(string_agg(stamp,'' ORDER BY recording),'')) FROM ({await _stamps(conn)}) s"
    return await _value(conn, query)


async def alone(conn: AsyncConnection) -> bool:
    """Whether this transaction is the only one that refreshes. A second worker must wait."""
    return bool(await _value(conn, "SELECT pg_try_advisory_xact_lock(%s)", (_LOCK,)))


async def hold_search(conn: AsyncConnection) -> None:
    """Wait to be the only one that writes search rows, until this transaction ends.

    Edits have their own lock, so that they wait for one step of the search rows at most, and not
    for the other summaries of a large recording. PostgreSQL serves the waiting in order.
    """
    await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_SEARCH,))


class _Moved(Exception):
    """A load committed meanwhile. Ends the transaction, so that nothing mixed is stored."""


async def _due(conn: AsyncConnection) -> list[tuple[str, UUID]]:
    """Recordings that have gone, then the newest ones whose load a step has not read."""
    return await (
        await conn.execute(
            f"""SELECT step,recording FROM (
                SELECT l.step,l.recording,NULL::timestamptz AS start FROM viewer_derived.loaded l
                WHERE NOT EXISTS(SELECT FROM radio.recording r WHERE r.uid=l.recording)
                    AND l.step=ANY(%(steps)s) AND coalesce(l.retry<=now(),true)
                UNION ALL SELECT x.step,s.recording,s.start FROM ({await _stamps(conn)}) s
                CROSS JOIN unnest(%(steps)s::text[]) x(step)
                LEFT JOIN viewer_derived.loaded l ON l.step=x.step AND l.recording=s.recording
                WHERE l.stamp IS DISTINCT FROM s.stamp
                    AND (l.failed IS DISTINCT FROM s.stamp OR l.retry<=now())) due
            ORDER BY start DESC NULLS FIRST,recording,step LIMIT 100""".encode(),
            {"steps": list(_STEPS)},
        )
    ).fetchall()


async def _one(db: Database, name: str, recording: UUID, known: list[Any]) -> bool:
    """Run one step for one recording. The rows and the note that they are there commit together.

    "known" is the last recording whose identities have numbers, and its load. They are stored
    first and on their own, because an edit that names one of them would wait for the whole step.
    """
    if known[:1] != [recording]:
        async with writing(db) as conn:
            if not await alone(conn):
                return False
            known[:] = [recording, await _stamp(conn, recording)]
            await know(conn, recording)
    async with writing(db) as conn:
        if not await alone(conn):
            return False
        before = known[1]
        await _STEPS[name](conn, recording)
        if await _stamp(conn, recording) != before:
            known.clear()
            raise _Moved
        if before is None:
            await conn.execute(
                "DELETE FROM viewer_derived.loaded WHERE step=%s AND recording=%s",
                (name, recording),
            )
        else:
            await conn.execute(
                """INSERT INTO viewer_derived.loaded(step,recording,stamp) VALUES(%s,%s,%s)
                ON CONFLICT(step,recording) DO UPDATE
                SET stamp=excluded.stamp,at=now(),failed=NULL,retry=NULL""",
                (name, recording, before),
            )
    return True


async def _failed(
    db: Database, name: str, recording: UUID, tried: str | None, error: Exception
) -> None:
    """Put one bad load of a recording aside for a while, so that it cannot hold up the others.

    "tried" is the load that failed. Another one may be there by now, and that one is due.
    """
    # Only the kind of error: its text can hold values.
    print(f"viewer refresh: {name} failed ({type(error).__name__})", file=sys.stderr, flush=True)
    async with db.edit() as conn:
        await conn.execute(
            """INSERT INTO viewer_derived.loaded(step,recording,failed,retry)
            VALUES(%(step)s,%(recording)s,%(stamp)s,now()+interval '10 minutes')
            ON CONFLICT(step,recording) DO UPDATE SET failed=excluded.failed,retry=excluded.retry""",
            {"step": name, "recording": recording, "stamp": tried or await _stamp(conn, recording)},
        )


async def _over_all(db: Database, *, quiet: bool) -> None:
    for name, rebuild in _WHOLE.items():
        async with writing(db) as conn:
            if not await alone(conn):
                return
            before = await _all(conn)
            due = await _value(
                conn,
                """SELECT stamp IS DISTINCT FROM %s AND (%s OR at<now()-%s*interval '1 second')
                FROM viewer_derived.refreshed WHERE step=%s""",
                (before, quiet, _PAUSE, name),
            )
            if due is False:
                continue
            await rebuild(conn)
            if await _all(conn) == before:
                await conn.execute(
                    """INSERT INTO viewer_derived.refreshed(step,stamp,at) VALUES(%s,%s,now())
                    ON CONFLICT(step) DO UPDATE SET stamp=excluded.stamp,at=excluded.at""",
                    (name, before),
                )


async def refresh(db: Database, seconds: float = _BUDGET) -> bool:
    """Catch up with the search copy for about so long. Return whether everything was read."""
    discover()
    end = time.monotonic() + seconds
    known: list[Any] = []
    while True:
        async with writing(db) as conn:
            if not await ready(conn):
                return False
            begun = await _value(conn, "SELECT now()")
            due = await _due(conn)
        if not due or time.monotonic() >= end:
            break
        for name, recording in due:
            if time.monotonic() >= end:
                break
            try:
                if not await _one(db, name, recording, known):
                    return False
            except _Moved:
                continue
            except Exception as error:  # noqa: BLE001 - one bad recording must not stop the others
                tried = known[1] if known[:1] == [recording] else None
                known.clear()
                await _failed(db, name, recording, tried, error)
    await _over_all(db, quiet=not due)
    if due:
        return False
    async with db.edit() as conn:
        if await alone(conn):
            await _note(conn, begun)
    return True


async def _note(conn: AsyncConnection, at: Any) -> None:
    """Every step that has read everything matched the search copy at this time."""
    await conn.execute(
        """INSERT INTO viewer_derived.refreshed(step,at)
        SELECT step,%(at)s FROM unnest(%(steps)s::text[]) given(step)
        WHERE NOT EXISTS(SELECT FROM viewer_derived.loaded l WHERE l.step=given.step AND l.failed IS NOT NULL)
        ON CONFLICT(step) DO UPDATE SET at=excluded.at""",
        {"steps": list(_STEPS), "at": at},
    )
    await conn.execute(
        """UPDATE viewer_derived.refreshed SET at=%s
        WHERE step=ANY(%s) AND stamp=%s""",
        (at, list(_WHOLE), await _all(conn)),
    )


_running: dict[str, asyncio.Task[Any]] = {}


def beside(name: str, work: Callable[[Database], Awaitable[Any]], db: Database) -> None:
    """Start work that the other regular checks must not wait for, unless it still runs."""

    async def run() -> None:
        await work(db)

    before = _running.get(name)
    if before and not before.done():
        return
    _running[name] = asyncio.create_task(run())
    if before:
        before.result()  # the worker reports what went wrong


@jobs.every(1)
async def _tick(db: Database) -> None:
    beside("recordings", refresh, db)


async def _arriving(conn: AsyncConnection) -> bool:
    """Whether a shared harvest still has recordings to load, or to load again for a new release."""
    there = await existing(conn, "radio.harvest_job", "radio.harvest_source", "radio.harvest_move")
    parts = ["false"]
    if "radio.harvest_job" in there:
        # After a release move the queue that lost has jobs that nobody will load. The first move
        # makes this table, so the right to read it can be missing. Those jobs then still count.
        lost = ""
        if "radio.harvest_move" in there and await _value(
            conn, "SELECT has_table_privilege('radio.harvest_move','SELECT')"
        ):
            lost = """AND NOT EXISTS(SELECT FROM radio.harvest_move m
                WHERE m.phase='accepted' AND m.previous=j.plan OR m.phase='reverted' AND m.plan=j.plan)"""
        parts.append(f"""EXISTS(SELECT FROM radio.harvest_job j
            WHERE (j.state IN ('kept','ready','running') OR j.state='done' AND j.loaded IS NULL) {lost})""")
    if "radio.harvest_source" in there:
        parts.append(f"""EXISTS(SELECT FROM radio.harvest_source h
            WHERE coalesce((to_jsonb(h)->>'loader')::int,1)<{LOADER})""")
    return await _value(conn, f"SELECT {' OR '.join(parts)}")


async def status(conn: AsyncConnection, name: str = "") -> dict[str, Any]:
    """What each summary reply says about its age.

    "refreshed" is when the summary last matched the search copy. "loading" is true while
    recordings wait to be loaded or while this summary has not read all that are loaded. Without a
    name, it describes the loader's own counts, which change together with the items.
    """
    discover()
    behind = 0
    at = await _value(conn, "SELECT now()")
    if name in _WHOLE:
        behind = await _value(
            conn,
            """SELECT count(*) FROM (VALUES(1)) one WHERE NOT EXISTS(
                SELECT FROM viewer_derived.refreshed WHERE step=%s AND stamp=%s)""",
            (name, await _all(conn)),
        )
    elif name:
        behind = await _value(
            conn,
            f"""SELECT count(*) FROM ({await _stamps(conn)}) s
            FULL JOIN (SELECT * FROM viewer_derived.loaded WHERE step=%s) l USING(recording)
            WHERE l.stamp IS DISTINCT FROM s.stamp""",
            (name,),
        )
    if behind:
        at = await _value(conn, "SELECT at FROM viewer_derived.refreshed WHERE step=%s", (name,))
    return {
        "refreshed": written(at) if at else None,
        "loading": bool(behind) or await _arriving(conn),
    }


async def know(conn: AsyncConnection, recording: UUID) -> None:
    """Give every identity of a recording a number that a reload does not change."""
    await conn.execute(
        """WITH heard AS MATERIALIZED (SELECT DISTINCT x.party_id FROM radio.event e
            CROSS JOIN LATERAL (SELECT party_id FROM radio.event_party WHERE event_id=e.id OFFSET 0) x
            WHERE e.recording_id=(SELECT id FROM radio.recording WHERE uid=%s))
        INSERT INTO viewer_derived.identity(scheme,value) SELECT p.scheme,p.value
        FROM heard JOIN radio.party p ON p.id=heard.party_id
        WHERE NOT EXISTS(SELECT FROM viewer_derived.identity i
            WHERE i.scheme=p.scheme AND i.value=p.value)
        ORDER BY 1,2 ON CONFLICT DO NOTHING""",
        (recording,),
    )
