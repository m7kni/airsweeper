"""The process that does background work beside the web server."""

from __future__ import annotations

import asyncio
import importlib
import multiprocessing
import pkgutil
import signal
import sys
import threading
import time
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from uuid import UUID, uuid4

import psycopg

from airsweeper import telemetry, viewer
from airsweeper.viewer import jobs, refresh, work_signals
from airsweeper.viewer.db import Database
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.settings import Settings

_PAUSE = 0.5
_STEP_SECONDS = 60


def _discover() -> None:
    """Import every module of the viewer, so that each can register its work."""
    for module in pkgutil.walk_packages(viewer.__path__, viewer.__name__ + "."):
        importlib.import_module(module.name)


class _Lanes:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.stop = asyncio.Event()
        self.parent = multiprocessing.parent_process()

    @property
    def over(self) -> bool:
        """Asked to stop, or the server is gone."""
        return self.stop.is_set() or bool(self.parent and not self.parent.is_alive())

    async def rest(self, seconds: float = _PAUSE) -> None:
        end = time.monotonic() + seconds
        while not self.over and time.monotonic() < end:
            await asyncio.sleep(min(_PAUSE, seconds))

    async def queue(self, db: Database, group: jobs.Group) -> None:
        me = uuid4()
        signals = work_signals.work
        while not self.over:
            try:
                report = jobs.JobState() if signals.tracer or signals.metrics else None
                async with db.edit() as conn:
                    number = await jobs.claim(conn, me, group, report=report)
                if number:
                    await self.run(db, number, me, group, report)
                else:
                    await self.rest()
            except psycopg.Error as error:
                _say("cannot take a job", error)
                await self.rest(5)

    async def run(
        self, db: Database, number: UUID, me: UUID, lane: jobs.Group, report: jobs.JobState | None
    ) -> None:
        signals = work_signals.work
        began = time.monotonic()
        retries = 0
        labels = {"kind": report.kind if report else "other", "lane": lane}
        span = (
            signals.tracer.start_span("viewer.job", attributes=labels) if signals.tracer else None
        )
        outcome = "interrupted"
        try:
            going = not report or report.state == "running"
            while going:
                if self.over:
                    async with db.edit() as conn:
                        released = await jobs.release(conn, number, me)
                    outcome = "released" if released else "lost"
                    return
                # Do not report changes from a rolled-back step or retry.
                after = replace(report) if report else None
                try:
                    async with db.edit(_STEP_SECONDS) as conn:
                        going = await jobs.step(conn, number, me, report=after)
                    report = after
                except Exception as error:  # noqa: BLE001 - a bad job must not stop the lane
                    _say("a job had an error", error)
                    after = replace(report) if report else None
                    async with db.edit() as conn:
                        going = await jobs.trouble(
                            conn,
                            number,
                            me,
                            final=not isinstance(error, psycopg.OperationalError),
                            why=str(error) if isinstance(error, Problem) else None,
                            report=after,
                        )
                    report = after
                    if going and report:
                        retries += 1
                        signals.count("job.outcomes", outcome="retry", **labels)
                        if span:
                            span.add_event("retry", {"tries": report.tries})
                    await self.rest(1)
            if report:
                outcome = report.state
        finally:
            signals.duration("job.duration", began, outcome=outcome, **labels)
            signals.count("job.outcomes", outcome=outcome, **labels)
            if span and report:
                from opentelemetry.trace import StatusCode

                span.set_attributes(
                    {
                        "outcome": outcome,
                        "progress": report.progress,
                        "tries": report.tries,
                        "retries": retries,
                    }
                )
                if report.total is not None:
                    span.set_attribute("total", report.total)
                if outcome in ("failed", "interrupted", "lost"):
                    span.set_status(StatusCode.ERROR)
                span.end()

    async def queue_readings(self, db: Database) -> None:
        """Sample even while both queues are busy, without a query on every poll."""
        kinds = {kind: lane for kind, (lane, _) in jobs.HANDLERS.items()}
        while not self.over:
            waiting = {"quick": 0, "slow": 0}
            oldest = {"quick": 0.0, "slow": 0.0}
            try:
                async with db.edit() as conn:
                    rows = await conn.execute(
                        """SELECT kind,count(*),extract(epoch FROM now()-min(made))::float8
                        FROM viewer.job WHERE kind=ANY(%s) AND
                        (state='waiting' OR state='running' AND lease<now()) GROUP BY kind""",
                        (list(kinds),),
                    )
                    async for kind, count, age in rows:
                        lane = kinds[kind]
                        waiting[lane] += count
                        oldest[lane] = max(oldest[lane], age)
                for lane, count in waiting.items():
                    work_signals.work.gauge("queue.waiting", count, lane=lane)
                    work_signals.work.gauge("queue.oldest", oldest[lane], lane=lane)
            except psycopg.Error as error:
                _say("cannot measure the queue", error)
            await self.rest(10)

    async def _repeat(self, db: Database, seconds: float, tick: jobs.Tick) -> None:
        # Wait after each run, so a slow check never overlaps itself or queues up retries.
        module = tick.__module__.removeprefix("airsweeper.viewer.")
        name = f"{module}.{getattr(tick, '__name__', 'other')}"
        while not self.over:
            try:
                with work_signals.work.tick(name):
                    await tick(db)
            except Exception as error:  # noqa: BLE001 - the same for a regular check
                _say("a regular check had an error", error)
            await self.rest(seconds)

    async def listen(self, db: Database) -> None:
        """Wake the recording lane early. Its regular tick also repairs missed notices."""
        while not self.over:
            try:
                async with await psycopg.AsyncConnection.connect(
                    self.settings.read_dsn, autocommit=True, connect_timeout=5
                ) as conn:
                    await conn.execute("LISTEN viewer_load")
                    await refresh._tick(db)
                    while not self.over:
                        async for _ in conn.notifies(timeout=1, stop_after=1):
                            await refresh._tick(db)
            except psycopg.Error as error:
                _say("cannot listen for recordings", error)
                await self.rest(5)

    async def ticks(self, db: Database) -> None:
        running = [
            asyncio.create_task(self._repeat(db, seconds, tick)) for seconds, tick in jobs.TICKS
        ]
        try:
            while not self.over:
                await self.rest()
        finally:
            self.stop.set()
            # Give active checks time to finish, including refresh.beside work. Stop the
            # registrations first so none can start another refresh while we drain them.
            deadline = time.monotonic() + _STEP_SECONDS
            await _finish_checks(running, deadline)
            await _finish_checks(list(refresh._running.values()), deadline)
            refresh._running.clear()

    async def all(self) -> None:
        # The queues have their own pools. The checks need one edit slot each, including
        # any delegated refresh: a lock holder and its waiter must not use up the pool.
        read, edit = self.settings.read_dsn, self.settings.edit_dsn
        quick, slow = Database(read, edit), Database(read, edit)
        checks = Database(read, edit, edit_size=max(1, len(jobs.TICKS)))
        databases = (quick, slow, checks)
        loop = asyncio.get_running_loop()
        loop.add_signal_handler(signal.SIGTERM, self.stop.set)
        # Ctrl-C reaches the whole group. The server then ends this process in good order.
        loop.add_signal_handler(signal.SIGINT, lambda: None)
        try:
            for db in databases:
                await db.open()
            # All lanes share the same two roles. Do not claim a job or launch even
            # the first periodic check until both pass. The supervisor retries on exit.
            try:
                if not await checks.check_worker():
                    # During a full search rebuild, finish one existing bulk edit so
                    # it records its missing items. No new ticks or slow work may start.
                    me, report = uuid4(), jobs.JobState()
                    async with quick.edit() as conn:
                        number = await jobs.claim(conn, me, "quick", report=report)
                        if number and report.kind != "edit":
                            raise Problem("wrong_schema", "The search copy is not attached.", 503)
                    if not number:
                        return
                    await self.run(quick, number, me, "quick", report)
                    # A standalone worker has no supervisor to restart it after the
                    # rebuild. Wait for both ledgers before resuming normal work.
                    while not self.over:
                        await self.rest(2)
                        try:
                            await checks.check()
                        except Problem, psycopg.Error:
                            continue
                        break
                    if self.over:
                        return
            except (Problem, psycopg.Error) as error:
                _say("cannot verify database migrations", error)
                return
            async with asyncio.TaskGroup() as group:
                group.create_task(self.queue(quick, "quick"))
                group.create_task(self.queue(slow, "slow"))
                group.create_task(self.ticks(checks))
                group.create_task(self.listen(checks))
                if work_signals.work.metrics:
                    group.create_task(self.queue_readings(quick))
        finally:
            loop.remove_signal_handler(signal.SIGTERM)
            loop.remove_signal_handler(signal.SIGINT)
            for db in databases:
                await db.close()


async def _finish_checks(tasks: Sequence[asyncio.Task[None]], deadline: float) -> None:
    if tasks:
        _, pending = await asyncio.wait(tasks, timeout=max(0, deadline - time.monotonic()))
        for task in pending:
            task.cancel()
        for result in await asyncio.gather(*tasks, return_exceptions=True):
            if isinstance(result, Exception):
                _say("a regular check had an error", result)


def _say(what: str, error: Exception) -> None:
    # Only the kind of error: its text can hold values and host names.
    print(f"viewer worker: {what} ({type(error).__name__})", file=sys.stderr, flush=True)


def main(settings: Settings) -> None:
    """Work until the process is told to stop or its parent has gone."""
    telemetry.init("radio-viewer", instance="worker", source=__file__)
    try:
        with work_signals.exporting("worker") as signals:
            previous, work_signals.work = work_signals.work, signals
            try:
                _discover()
                jobs.settings = settings
                asyncio.run(_Lanes(settings).all())
            finally:
                work_signals.work = previous
    finally:
        # all() takes ownership of SIGTERM while it drains the lanes.
        telemetry.shutdown()


@contextmanager
def beside(settings: Settings) -> Generator[None]:
    """Keep one worker process running, if editing is set up."""
    if not settings.edit_dsn:
        yield
        return
    context = multiprocessing.get_context("spawn")
    process = context.Process(target=main, args=(settings,), daemon=True)
    process.start()
    stopping = threading.Event()
    switching = threading.Lock()
    with work_signals.exporting("supervisor") as signals:

        def watch() -> None:
            nonlocal process
            while True:
                process.join()
                if stopping.wait(5):
                    return
                with switching:
                    if stopping.is_set():
                        return
                    print(
                        "viewer worker: it stopped, so it is starting again",
                        file=sys.stderr,
                        flush=True,
                    )
                    process = context.Process(target=main, args=(settings,), daemon=True)
                    process.start()
                    signals.count("worker.restarts")

        watcher = threading.Thread(target=watch, daemon=True)
        watcher.start()
        try:
            yield
        finally:
            with switching:
                stopping.set()
                process.terminate()
            watcher.join(_STEP_SECONDS)
