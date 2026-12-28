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
from uuid import UUID, uuid4

import psycopg

from airsweeper import viewer
from airsweeper.viewer import jobs, refresh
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
        while not self.over:
            try:
                async with db.edit() as conn:
                    number = await jobs.claim(conn, me, group)
                if number:
                    await self.run(db, number, me)
                else:
                    await self.rest()
            except psycopg.Error as error:
                _say("cannot take a job", error)
                await self.rest(5)

    async def run(self, db: Database, number: UUID, me: UUID) -> None:
        going = True
        while going:
            if self.over:
                async with db.edit() as conn:
                    await jobs.release(conn, number, me)
                return
            try:
                async with db.edit(_STEP_SECONDS) as conn:
                    going = await jobs.step(conn, number, me)
            except Exception as error:  # noqa: BLE001 - a job may fail in any way, and the lane must live on
                _say("a job had an error", error)
                async with db.edit() as conn:
                    going = await jobs.trouble(
                        conn,
                        number,
                        me,
                        final=not isinstance(error, psycopg.OperationalError),
                        why=str(error) if isinstance(error, Problem) else None,
                    )
                await self.rest(1)

    async def _repeat(self, db: Database, seconds: float, tick: jobs.Tick) -> None:
        # Wait after each run, so a slow check never overlaps itself or queues up retries.
        while not self.over:
            try:
                await tick(db)
            except Exception as error:  # noqa: BLE001 - the same for a regular check
                _say("a regular check had an error", error)
            await self.rest(seconds)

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
                    me = uuid4()
                    async with quick.edit() as conn:
                        number = await jobs.claim(conn, me, "quick")
                        if number and await (
                            await conn.execute("SELECT kind FROM viewer.job WHERE id=%s", (number,))
                        ).fetchone() != ("edit",):
                            raise Problem("wrong_schema", "The search copy is not attached.", 503)
                    if not number:
                        return
                    await self.run(quick, number, me)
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
    _discover()
    jobs.settings = settings
    asyncio.run(_Lanes(settings).all())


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

    def watch() -> None:
        nonlocal process
        while True:
            process.join()
            if stopping.wait(5):
                return
            print("viewer worker: it stopped, so it is starting again", file=sys.stderr, flush=True)
            process = context.Process(target=main, args=(settings,), daemon=True)
            process.start()

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        yield
    finally:
        stopping.set()
        process.terminate()
        watcher.join(_STEP_SECONDS)
