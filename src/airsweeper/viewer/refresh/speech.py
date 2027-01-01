"""Recount the speech archive on a timer, not on the speech or loader write path."""

import sys
from time import monotonic

from psycopg import errors

from airsweeper.viewer import jobs, refresh, speech_status
from airsweeper.viewer.db import Database

_LOCK = 319000406
_TIMEOUT = 30


async def rebuild(db: Database) -> None:
    """Replace the last good result only when a whole recount commits."""
    began = monotonic()
    try:
        async with db.edit(_TIMEOUT) as conn:
            needed = speech_status.ARCHIVE_TABLES + speech_status.SOURCES
            if len(await refresh.existing(conn, *needed)) != len(needed):
                return
            if not await refresh._value(conn, "SELECT pg_try_advisory_xact_lock(%s)", (_LOCK,)):
                return
            counts = await speech_status.publish(conn)
    except errors.QueryCanceled:
        # Catch after the transaction rolls back, including a cancelled retirement.
        print(
            "viewer refresh: speech recount timed out; keeping last totals; "
            f"elapsed_ms={round((monotonic() - began) * 1000)}",
            file=sys.stderr,
            flush=True,
        )
    else:
        # The edit context has committed both the new totals and the worklist.
        states = " ".join(f"{state}={counts[state]}" for state in speech_status.STATES)
        print(
            f"viewer refresh: speech recount published; {states}; "
            f"elapsed_ms={round((monotonic() - began) * 1000)}",
            file=sys.stderr,
            flush=True,
        )


@jobs.every(300)
async def _tick(db: Database) -> None:
    refresh.beside("speech", rebuild, db)
