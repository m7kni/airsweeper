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
from collections.abc import Generator
from contextlib import contextmanager
from uuid import UUID, uuid4

import psycopg

from airsweeper import viewer
from airsweeper.viewer import jobs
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

    async def ticks(self, db: Database) -> None:
        due = [(0.0, seconds, tick) for seconds, tick in jobs.TICKS]
        while not self.over:
            for place, (when, seconds, tick) in enumerate(due):
                if self.over or time.monotonic() < when:
                    continue
                try:
                    await tick(db)
                except Exception as error:  # noqa: BLE001 - the same for a regular check
                    _say("a regular check had an error", error)
                due[place] = (time.monotonic() + seconds, seconds, tick)
            await self.rest()

    async def all(self) -> None:
        loop = asyncio.get_running_loop()
        loop.add_signal_handler(signal.SIGTERM, self.stop.set)
        # Ctrl-C reaches the whole group. The server then ends this process in good order.
        loop.add_signal_handler(signal.SIGINT, lambda: None)
        # Each lane has its own connections, so none can wait for another's.
        databases = [Database(self.settings.read_dsn, self.settings.edit_dsn) for _ in range(3)]
        for db in databases:
            await db.open()
        try:
            await asyncio.gather(
                self.queue(databases[0], "quick"),
                self.queue(databases[1], "slow"),
                self.ticks(databases[2]),
            )
        finally:
            for db in databases:
                await db.close()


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
