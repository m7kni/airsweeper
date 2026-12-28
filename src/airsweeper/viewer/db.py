"""Two small connection pools: one that can only read, and one for edits."""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from time import monotonic
from typing import TYPE_CHECKING

from psycopg import AsyncConnection, IsolationLevel, errors
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from airsweeper.viewer.errors import Problem

if TYPE_CHECKING:
    from opentelemetry.metrics import Meter

SCHEMA = 1  # the search_version this code reads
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
    metrics: _PoolMetrics | None,
    name: str,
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
        pools = {"read": self._read}
        if self._edit:
            pools["edit"] = self._edit
        self._metrics = _PoolMetrics(meter, pools) if meter is not None else None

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
        async with _limited(self._read, seconds, self._metrics, "read") as conn:
            yield conn

    @asynccontextmanager
    async def edit(self, seconds: float = READ_SECONDS) -> AsyncGenerator[AsyncConnection]:
        """One transaction, committed at the end and rolled back on an error."""
        if not self._edit:
            raise Problem("read_only", "Editing is not set up on this viewer.", 403)
        async with _limited(self._edit, seconds, self._metrics, "edit") as conn:
            yield conn

    async def check(self) -> None:
        """Raise unless the search database answers and has the schema this code reads."""
        wrong = Problem("wrong_schema", "The search database has another schema version.", 503)
        async with self.read(3) as conn:
            try:
                row = await (
                    await conn.execute("SELECT max(version) FROM search_version")
                ).fetchone()
            except errors.UndefinedTable as error:
                raise wrong from error
        if row != (SCHEMA,):
            raise wrong
