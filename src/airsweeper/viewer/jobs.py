"""Background work in a table. It survives a restart, and one job has one worker at a time.

A job runs in short steps, one transaction each. The step's work, its progress and its proof of
ownership commit together. So a worker that dies loses only the step it was in, and a worker that
was thought dead cannot add to a job that another one has taken over.

A module of the viewer adds work with @handler or @every. The worker finds it without a list.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import class_row, dict_row
from psycopg.types.json import Jsonb

from airsweeper.viewer.db import Database
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.paging import stamp
from airsweeper.viewer.settings import Settings

LEASE = "interval '30 seconds'"
TRIES = 5
Group = Literal["quick", "slow"]


@dataclass(slots=True)
class Job:
    """What a step may read, and the four fields it may set. "place" is its own bookmark."""

    id: UUID
    kind: str
    spec: dict[str, Any]
    cancel: bool
    progress: int
    total: int | None
    place: int
    result: Any


@dataclass(slots=True)
class JobState:
    """Only the fixed kind, state and counts, without the job's input or output."""

    kind: str = "other"
    state: str = "lost"
    tries: int = 0
    progress: int = 0
    total: int | None = None


Step = Callable[[AsyncConnection, Job], Awaitable[bool]]
Tick = Callable[[Database], Awaitable[None]]
HANDLERS: dict[str, tuple[Group, Step]] = {}
TICKS: list[tuple[float, Tick]] = []
settings: Settings | None = None  # the worker sets it, for work that also needs the folders


def handler(kind: str, group: Group = "quick") -> Callable[[Step], Step]:
    """Run jobs of this kind with a step, which returns True after the last one.

    The two groups run beside each other, so a long export cannot hold up an edit.
    """

    def add(step: Step) -> Step:
        HANDLERS[kind] = (group, step)
        return step

    return add


def every(seconds: float) -> Callable[[Tick], Tick]:
    """Call this at the start of the worker and then after each pause of so many seconds."""

    def add(tick: Tick) -> Tick:
        TICKS.append((seconds, tick))
        return tick

    return add


async def add(
    conn: AsyncConnection, kind: str, spec: dict[str, Any], total: int | None = None
) -> UUID:
    row = await (
        await conn.execute(
            "INSERT INTO viewer.job(kind,spec,total) VALUES(%s,%s,%s) RETURNING id",
            (kind, Jsonb(spec), total),
        )
    ).fetchone()
    assert row
    return row[0]


async def claim(
    conn: AsyncConnection, worker: UUID, group: Group, *, report: JobState | None = None
) -> UUID | None:
    """Take the oldest job that waits or whose worker has gone quiet."""
    kinds = [kind for kind, (own, _) in HANDLERS.items() if own == group]
    row = await (
        await conn.execute(
            f"""UPDATE viewer.job SET worker=%s,lease=clock_timestamp()+{LEASE},
                tries=tries+1,started=coalesce(started,now()),
                state=CASE WHEN tries>={TRIES} THEN 'failed' ELSE 'running' END,
                error=CASE WHEN tries>={TRIES} THEN 'It stopped the worker again and again.' END,
                finished=CASE WHEN tries>={TRIES} THEN now() END
            WHERE seq=(SELECT seq FROM viewer.job WHERE kind=ANY(%s)
                AND NOT (spec ? '_paused') AND (state='waiting'
                OR state='running' AND lease<clock_timestamp()) ORDER BY seq
                LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING id,kind,state,tries,progress,total""",
            (worker, kinds),
        )
    ).fetchone()
    if row and report is not None:
        _, report.kind, report.state, report.tries, report.progress, report.total = row
    return row[0] if row else None


async def step(
    conn: AsyncConnection, number: UUID, worker: UUID, *, report: JobState | None = None
) -> bool:
    """Do one step inside the caller's transaction. Return whether to go on with this job."""
    # A lost connection must not hold the row, or nobody could take the job over.
    await conn.execute("SELECT set_config('idle_in_transaction_session_timeout','60s',true)")
    async with conn.cursor(row_factory=class_row(Job)) as cursor:
        await cursor.execute(
            """SELECT id,kind,spec-'_control' AS spec,cancel,progress,total,place,result FROM viewer.job
            WHERE id=%s AND worker=%s AND state='running' FOR UPDATE""",
            (number, worker),
        )
        job = await cursor.fetchone()
    if not job:
        if report is not None and report.state != "failed":
            report.state = "lost"
        return False
    if job.cancel:
        state = "cancelled"
    else:
        state = "done" if await HANDLERS[job.kind][1](conn, job) else "running"
    await conn.execute(
        f"""UPDATE viewer.job SET state=%(state)s,progress=%(progress)s,total=%(total)s,
            place=%(place)s,result=%(result)s,tries=1,lease=clock_timestamp()+{LEASE},
            finished=CASE WHEN %(state)s<>'running' THEN clock_timestamp() END WHERE id=%(id)s""",
        {
            "state": state,
            "progress": job.progress,
            "total": job.total,
            "place": job.place,
            "result": None if job.result is None else Jsonb(job.result),
            "id": number,
        },
    )
    if report is not None:
        report.state, report.tries = state, 1
        report.progress, report.total = job.progress, job.total
    return state == "running"


async def trouble(
    conn: AsyncConnection,
    number: UUID,
    worker: UUID,
    *,
    final: bool,
    why: str | None = None,
    report: JobState | None = None,
) -> bool:
    """Note a step that failed, and why if that can be shown. Return whether to try it again."""
    row = await (
        await conn.execute(
            """UPDATE viewer.job SET tries=tries+1,
                state=CASE WHEN %(final)s OR tries>=%(most)s THEN 'failed' ELSE state END,
                error=CASE WHEN %(final)s OR tries>=%(most)s THEN
                    coalesce(%(why)s::text,
                        'It stopped because of an error. What was done before that is kept.') END,
                finished=CASE WHEN %(final)s OR tries>=%(most)s THEN clock_timestamp() END
            WHERE id=%(id)s AND worker=%(worker)s AND state='running' RETURNING state,tries""",
            {"final": final, "most": TRIES, "id": number, "worker": worker, "why": why},
        )
    ).fetchone()
    if report is not None:
        report.state, report.tries = row if row else ("lost", report.tries)
    return bool(row and row[0] == "running")


async def release(conn: AsyncConnection, number: UUID, worker: UUID) -> bool:
    """Give an unfinished job back, so that the next worker need not wait for the lease."""
    updated = await conn.execute(
        """UPDATE viewer.job SET state='waiting',worker=NULL,lease=NULL,tries=0
        WHERE id=%s AND worker=%s AND state='running'""",
        (number, worker),
    )
    return updated.rowcount == 1


async def cancel(conn: AsyncConnection, number: UUID) -> dict[str, Any]:
    """Stop a job before its next step. What it has done stays, and its change can be undone."""
    await conn.execute(
        """UPDATE viewer.job SET cancel=true,
            state=CASE state WHEN 'waiting' THEN 'cancelled' ELSE state END,
            finished=CASE state WHEN 'waiting' THEN now() END
        WHERE id=%s AND state IN ('waiting','running')""",
        (number,),
    )
    return await show(conn, number)


def _public(row: dict[str, Any]) -> dict[str, Any]:
    times = {
        name: stamp(row[name]) if isinstance(row[name], datetime) else None
        for name in ("made", "started", "finished")
    }
    names = ("kind", "state", "progress", "total", "result", "error")
    return {"id": str(row["id"]), **{name: row[name] for name in names}, **times}


async def show(conn: AsyncConnection, number: UUID) -> dict[str, Any]:
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute("SELECT * FROM viewer.job WHERE id=%s", (number,))
        row = await cursor.fetchone()
    if not row:
        raise Problem("no_job", "There is no such job.", 404)
    return _public(row)


async def newest(
    conn: AsyncConnection, limit: int = 100, *, include_cancel: bool = False
) -> list[dict[str, Any]]:
    """List recent jobs and, when requested by an editor, offer cancellation."""
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute("SELECT * FROM viewer.job ORDER BY seq DESC LIMIT %s", (limit,))
        return [
            _public(row) | ({"cancellable": True} if include_cancel and _cancellable(row) else {})
            for row in await cursor.fetchall()
        ]


def _cancellable(row: dict[str, Any]) -> bool:
    return row["state"] in ("waiting", "running") and not row["cancel"]
