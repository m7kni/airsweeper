"""Two small connection pools: one that can only read, and one for edits."""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from psycopg import AsyncConnection, IsolationLevel, errors
from psycopg_pool import AsyncConnectionPool

from airsweeper.viewer import migrate
from airsweeper.viewer.errors import Problem

READ_SECONDS = 10.0

log = logging.getLogger(__name__)
# Its warnings quote the server's address and user. /readyz reports the same fault without them.
logging.getLogger("psycopg.pool").setLevel(logging.CRITICAL)


async def _read_only(conn: AsyncConnection) -> None:
    await conn.set_read_only(True)
    await conn.set_isolation_level(IsolationLevel.REPEATABLE_READ)


def _pool(dsn: str, size: int, configure=None) -> AsyncConnectionPool:
    return AsyncConnectionPool(
        dsn,
        kwargs={"connect_timeout": 3},
        min_size=1 if configure else 0,  # start the first read connection in the background
        max_size=size,
        timeout=4,
        reconnect_timeout=10,  # keeps the wait between tries short after an outage
        configure=configure,
        check=AsyncConnectionPool.check_connection,
        open=False,
    )


@asynccontextmanager
async def _limited(pool: AsyncConnectionPool, seconds: float) -> AsyncGenerator[AsyncConnection]:
    async with pool.connection() as conn:
        # The pool switches to autocommit for its check. One connection was once found stuck like
        # that. Its statements lose the settings below, and an edit would not be one transaction.
        if conn.autocommit:
            log.warning("a pooled connection was left in autocommit mode")
            await conn.set_autocommit(False)
        await conn.execute(
            """SELECT set_config('statement_timeout',%s,true),
                set_config('search_path','radio,public',true),set_config('TimeZone','UTC',true),
                set_config('jit','off',true)""",
            (str(max(1, round(seconds * 1000))),),
        )
        yield conn


class Database:
    def __init__(self, read_dsn: str, edit_dsn: str = "", *, edit_size: int = 2) -> None:
        self._read = _pool(read_dsn, 8, _read_only)
        self._edit = _pool(edit_dsn, edit_size) if edit_dsn else None

    async def open(self) -> None:
        """Start without waiting, so that the viewer can say that the database is away."""
        await self._read.open()
        if self._edit:
            await self._edit.open()

    async def close(self) -> None:
        await self._read.close()
        if self._edit:
            await self._edit.close()

    @asynccontextmanager
    async def read(self, seconds: float = READ_SECONDS) -> AsyncGenerator[AsyncConnection]:
        """One read-only snapshot. Each statement may take this many seconds.

        Cancelling the task that waits for a statement also stops it on the server.
        """
        async with _limited(self._read, seconds) as conn:
            yield conn

    @asynccontextmanager
    async def edit(self, seconds: float = READ_SECONDS) -> AsyncGenerator[AsyncConnection]:
        """One transaction, committed at the end and rolled back on an error."""
        if not self._edit:
            raise Problem("read_only", "Editing is not set up on this viewer.", 403)
        async with _limited(self._edit, seconds) as conn:
            yield conn

    async def check(self) -> None:
        """Raise unless the search database answers and has the schema this code reads."""
        async with self.read(3) as conn:
            try:
                await migrate.verify(conn, editing=self._edit is not None)
            except (
                ValueError,
                errors.UndefinedTable,
                errors.UndefinedColumn,
                errors.InvalidSchemaName,
                errors.InsufficientPrivilege,
            ) as error:
                raise Problem(
                    "wrong_schema", "Database migrations are incomplete or incompatible.", 503
                ) from error
