"""Two small connection pools: one that can only read, and one for edits."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from time import monotonic
from typing import TYPE_CHECKING

from psycopg import AsyncConnection, Error, IsolationLevel, errors
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from airsweeper.viewer import migrate
from airsweeper.viewer.errors import Problem

if TYPE_CHECKING:
    from opentelemetry.metrics import Meter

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


class _PoolMetrics:
    """Aggregate pool wait and connection use, without looking at connection details."""

    def __init__(self, meter: Meter, pools: dict[str, AsyncConnectionPool]) -> None:
        from opentelemetry.metrics import Observation

        seconds = (0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 4, 8, 16, 32)
        self.wait = meter.create_histogram(
            "db.client.connection.wait_time", unit="s", explicit_bucket_boundaries_advisory=seconds
        )
        self.use = meter.create_histogram(
            "db.client.connection.use_time", unit="s", explicit_bucket_boundaries_advisory=seconds
        )
        self.timeouts = meter.create_counter("db.client.connection.timeouts", unit="{timeout}")
        self.labels = {name: {"db.client.connection.pool.name": name} for name in pools}

        def size(_):
            for name, pool in pools.items():
                yield Observation(pool.get_stats()["pool_size"], self.labels[name])

        def pending(_):
            for name, pool in pools.items():
                yield Observation(pool.get_stats()["requests_waiting"], self.labels[name])

        meter.create_observable_up_down_counter(
            "radio.viewer.db.pool.size", [size], unit="{connection}"
        )
        meter.create_observable_up_down_counter(
            "db.client.connection.pending_requests", [pending], unit="{request}"
        )

    @asynccontextmanager
    async def connection(
        self, pool: AsyncConnectionPool, name: str
    ) -> AsyncGenerator[AsyncConnection]:
        labels = self.labels[name]
        asked = monotonic()
        borrowed = None
        try:
            async with pool.connection() as conn:
                borrowed = monotonic()
                self.wait.record(borrowed - asked, labels)
                yield conn
        except PoolTimeout:
            if borrowed is None:
                self.timeouts.add(1, labels)
            raise
        finally:
            if borrowed is None:
                self.wait.record(monotonic() - asked, labels)
            else:
                self.use.record(monotonic() - borrowed, labels)


@asynccontextmanager
async def _limited(
    pool: AsyncConnectionPool,
    seconds: float,
    *,
    metrics: _PoolMetrics | None = None,
    name: str = "",
) -> AsyncGenerator[AsyncConnection]:
    checkout = metrics.connection(pool, name) if metrics else pool.connection()
    async with checkout as conn:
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
    def __init__(
        self, read_dsn: str, edit_dsn: str = "", *, edit_size: int = 2, meter: Meter | None = None
    ) -> None:
        self._read = _pool(read_dsn, 8, _read_only)
        self._edit = _pool(edit_dsn, edit_size) if edit_dsn else None
        self._pending: set[AsyncConnectionPool] = set()
        self.incompatible = False
        pools = {"read": self._read}
        if self._edit:
            pools["edit"] = self._edit
        self._metrics = _PoolMetrics(meter, pools) if meter is not None else None

    async def open(self) -> None:
        """Start without waiting, so that the viewer can say that the database is away."""
        await self._read.open()
        if self._edit:
            await self._edit.open()

    async def start_serving(self) -> None:
        """Verify before serving. Keep health and offline pages available during an outage.

        A pool that could not be checked stays closed to handlers until verification
        succeeds on the connection they would use, including after a late migration.
        """
        self._pending.add(self._read)
        if self._edit:
            self._pending.add(self._edit)
        with suppress(Problem, Error, TimeoutError):
            async with asyncio.timeout(1):
                await self.check()

    async def close(self) -> None:
        await self._read.close()
        if self._edit:
            await self._edit.close()

    @asynccontextmanager
    async def read(self, seconds: float = READ_SECONDS) -> AsyncGenerator[AsyncConnection]:
        """One read-only snapshot. Each statement may take this many seconds.

        Cancelling the task that waits for a statement also stops it on the server.
        """
        async with _limited(self._read, seconds, metrics=self._metrics, name="read") as conn:
            # Let handlers report no_copy in this read-only snapshot. Keep the gate
            # pending until the replacement itself has passed verification.
            if self._read in self._pending and await _verify(
                conn, editing=False, allow_detached=True
            ):
                self._pending.discard(self._read)
            yield conn

    @asynccontextmanager
    async def edit(self, seconds: float = READ_SECONDS) -> AsyncGenerator[AsyncConnection]:
        """One transaction, committed at the end and rolled back on an error."""
        if not self._edit:
            raise Problem("read_only", "Editing is not set up on this viewer.", 403)
        if self._edit in self._pending:
            async with _limited(self._read, 3) as reader:
                await _verify(reader, editing=False, scope="loader")
        async with _limited(self._edit, seconds, metrics=self._metrics, name="edit") as conn:
            if self._edit in self._pending:
                await _verify(conn, editing=True, scope="editor")
                self._pending.discard(self._edit)
            yield conn

    async def check(self) -> None:
        """Require both configured roles to see compatible tables before serving."""
        await self._check(worker=False)

    async def check_worker(self) -> bool:
        """Verify both roles and tell the worker whether search is attached."""
        return await self._check(worker=True)

    async def _check(self, *, worker: bool) -> bool:
        pools = [self._read]
        if self._edit:
            pools.append(self._edit)
        attached = set()
        try:
            for pool in pools:
                async with _limited(pool, 3) as conn:
                    attached.add(
                        await _verify(
                            conn,
                            editing=self._edit is not None,
                            allow_detached=worker,
                            scope="reader" if pool is self._read else "editor",
                        )
                    )
            if len(attached) != 1:
                raise Problem("wrong_schema", "The database roles see different schemas.", 503)
        except (Problem, Error) as error:
            self._pending.update(pools)
            # A completely absent edit schema still allows search-only routes.
            if isinstance(error.__cause__, (ValueError, errors.UndefinedColumn)):
                self.incompatible = True
            raise
        self._pending.clear()
        self.incompatible = False
        return True in attached


async def _verify(
    conn: AsyncConnection,
    *,
    editing: bool,
    allow_detached: bool = False,
    scope: migrate.Scope = "reader",
) -> bool:
    try:
        return await migrate.verify(
            conn, editing=editing, allow_detached=allow_detached, scope=scope
        )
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
