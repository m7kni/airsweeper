"""A pooled connection that comes back in the wrong mode."""

import asyncio

import pytest

from airsweeper.viewer.db import Database
from tests.viewer.test_edits import World, world

__all__ = ["world"]

pytest_plugins = ["tests.test_listen_search"]


def run(world: World, work) -> None:
    async def go() -> None:
        db = Database(world.settings.read_dsn, world.settings.edit_dsn)
        await db.open()
        try:
            await work(db)
        finally:
            await db.close()

    asyncio.run(go())


async def leave(pool) -> None:
    async with pool.connection() as conn:
        await conn.set_autocommit(True)


def test_read_after_autocommit(world: World) -> None:
    async def work(db: Database) -> None:
        await leave(db._read)
        async with db.read() as conn:
            row = await (await conn.execute("SELECT current_setting('search_path')")).fetchone()
        assert row == ("radio,public",)

    run(world, work)


def test_failed_edit_after_autocommit(world: World) -> None:
    async def work(db: Database) -> None:
        assert db._edit
        await leave(db._edit)
        with pytest.raises(ZeroDivisionError):
            async with db.edit() as conn:
                await conn.execute("CREATE TEMP TABLE half_done(n int)")
                raise ZeroDivisionError
        async with db.edit() as conn:
            row = await (await conn.execute("SELECT to_regclass('half_done')")).fetchone()
        assert row == (None,), "a failed edit kept its first step"

    run(world, work)
