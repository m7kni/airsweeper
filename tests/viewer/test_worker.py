"""The worker keeps its periodic checks independent and drains them before closing the pools."""

import asyncio
from collections import Counter
from contextlib import suppress

import pytest

from airsweeper.viewer import jobs, refresh, worker
from airsweeper.viewer.db import Database
from airsweeper.viewer.refresh.search_items import _follow_edits
from airsweeper.viewer.settings import Settings
from tests.viewer.test_edits import World, world

__all__ = ["world"]
pytest_plugins = ["tests.test_listen_search"]


def test_slow_checks_do_not_stop_edit_ticks(monkeypatch: pytest.MonkeyPatch) -> None:
    async def exercise() -> None:
        lanes = worker._Lanes(Settings("", 0, (), "", "", {}, None, (), ""))
        seen: Counter[str] = Counter()
        finished: set[str] = set()
        resume = asyncio.Event()
        twice = asyncio.Event()
        looks = 0

        def slow(name: str) -> jobs.Tick:
            async def check(_db: Database) -> None:
                seen[name] += 1
                await resume.wait()
                finished.add(name)

            return check

        async def follow(_db: Database) -> None:
            nonlocal looks
            looks += 1
            if looks == 2:
                twice.set()

        names = ("export tidy", "alert delivery", "edit relinking")
        monkeypatch.setattr(jobs, "TICKS", [(0.05, slow(name)) for name in names] + [(1, follow)])
        running = asyncio.create_task(lanes.ticks(Database("")))
        try:
            with suppress(TimeoutError):
                await asyncio.wait_for(twice.wait(), 6)
            assert twice.is_set(), "slow checks held up the edit-follow tick"
            assert seen == dict.fromkeys(names, 1), (
                "a slow check overlapped itself or never started"
            )
            assert not finished
        finally:
            lanes.stop.set()
            resume.set()
            await asyncio.wait_for(running, 8)
        assert finished == set(names)
        assert seen == dict.fromkeys(names, 1), "a new check started during shutdown"

    asyncio.run(exercise())


def test_an_edit_slot_is_free_during_search_contention(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def exercise() -> None:
        lanes = worker._Lanes(world.settings)
        held: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        contending = asyncio.Event()
        unlock = asyncio.Event()
        followed = asyncio.Event()
        resume = asyncio.Event()
        checked: asyncio.Future[tuple | None] = asyncio.get_running_loop().create_future()
        drained = asyncio.Event()

        async def write_search_rows(db: Database) -> None:
            async with db.edit(60) as conn:
                await refresh.hold_search(conn)
                held.set_result(conn.info.backend_pid)
                await unlock.wait()
            # The refresh still needs the pool after its first transaction has finished.
            await resume.wait()
            async with db.edit() as conn:
                await conn.execute("SELECT 1")
            drained.set()

        async def start_recordings(db: Database) -> None:
            refresh.beside("recordings", write_search_rows, db)

        async def follow(db: Database) -> None:
            await held
            await _follow_edits(db)
            followed.set()

        async def independent(db: Database) -> None:
            await contending.wait()
            async with db.edit() as conn:
                row = await (await conn.execute("SELECT 42")).fetchone()
            checked.set_result(row)

        monkeypatch.setattr(refresh, "_running", {})
        monkeypatch.setattr(
            jobs, "TICKS", [(60, start_recordings), (60, follow), (60, independent)]
        )
        running = asyncio.create_task(lanes.all())
        try:
            async with asyncio.timeout(10):
                pid = await asyncio.shield(held)
                while world.pg.execute(
                    """SELECT EXISTS(SELECT FROM pg_locks WHERE locktype='advisory'
                    AND NOT granted AND %s=ANY(pg_blocking_pids(pid)))""",
                    (pid,),
                ).fetchone() != (True,):
                    await asyncio.sleep(0.02)
            contending.set()
            with suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(checked), 8)
            assert checked.done(), "no independent tick got an edit connection while search waited"
            assert checked.result() == (42,)
            unlock.set()
            await asyncio.wait_for(followed.wait(), 8)
            lanes.stop.set()
            try:
                await asyncio.wait_for(asyncio.shield(running), 1.5)
            except TimeoutError:
                pass  # The held refresh still needs to complete before the worker returns.
            else:
                pytest.fail("the worker returned before the held refresh finished")
        finally:
            lanes.stop.set()
            unlock.set()
            resume.set()
            await asyncio.wait_for(running, 10)
        assert drained.is_set(), "the refresh could not finish while its pool was open"

    asyncio.run(exercise())
