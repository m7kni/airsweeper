"""Publish speech totals and their worklist together, in bounded background transactions."""

import time

from psycopg import AsyncConnection

from airsweeper.viewer import jobs, refresh, speech_status
from airsweeper.viewer.db import Database

_LOCK = 319000406
_BATCH = 1_000
_PURGE = 5_000
_BUDGET = 8


class _Changed(Exception):
    """Discard the batch; a subsequent tick will remove the abandoned generation."""


async def _batch(conn: AsyncConnection) -> bool:
    """Do one unit of work. True means the next transaction may continue immediately."""
    if len(await refresh.existing(conn, *speech_status.ARCHIVE_TABLES)) != len(
        speech_status.ARCHIVE_TABLES
    ):
        return False
    if not await refresh._value(conn, "SELECT pg_try_advisory_xact_lock(%s)", (_LOCK,)):
        return False
    source = await (await conn.execute(speech_status.REVISIONS)).fetchone()
    if source is None:
        return False
    current = await (
        await conn.execute(
            """SELECT id,models,position,published FROM viewer_derived.speech_generation
            WHERE (radio,edits)=(%s,%s)""",
            source,
        )
    ).fetchone()
    if current and current[3]:
        return False
    obsolete = await refresh._value(
        conn,
        "SELECT id FROM viewer_derived.speech_generation WHERE (radio,edits)<>(%s,%s) LIMIT 1",
        source,
    )
    if obsolete:
        # No cascading delete of a whole archive in one worker transaction.
        gone = await conn.execute(
            """DELETE FROM viewer_derived.speech_unit u USING (
                SELECT model,event FROM viewer_derived.speech_unit
                WHERE generation=%s ORDER BY model,event LIMIT %s) old
            WHERE u.generation=%s AND (u.model,u.event)=(old.model,old.event)""",
            (obsolete, _PURGE, obsolete),
        )
        if not gone.rowcount:
            await conn.execute(
                "DELETE FROM viewer_derived.speech_total WHERE generation=%s", (obsolete,)
            )
            await conn.execute(
                "DELETE FROM viewer_derived.speech_generation WHERE id=%s", (obsolete,)
            )
        return True
    if current is None:
        models = await speech_status.registered(conn)
        current = await (
            await conn.execute(
                """INSERT INTO viewer_derived.speech_generation(radio,edits,models)
                VALUES(%s,%s,%s) RETURNING id,models,position,published""",
                (*source, models),
            )
        ).fetchone()
        assert current is not None
    generation, models, position, _ = current
    after, read = (
        await speech_status.build_batch(conn, generation, models, position, _BATCH)
        if models
        else (None, 0)
    )
    # A before/after comparison is safe under READ COMMITTED because the source
    # stamps change transactionally, with a fresh value even on undo. Readers
    # also check those revisions in their own snapshot before opening a list.
    changed = await conn.execute(
        f"""UPDATE viewer_derived.speech_generation g SET position=%s,published=%s
        FROM ({speech_status.REVISIONS}) s WHERE g.id=%s AND (g.radio,g.edits)=(s.radio,s.edits)""",
        (after if after is not None else position, read < _BATCH, generation),
    )
    if not changed.rowcount:
        raise _Changed
    return read == _BATCH


async def rebuild(db: Database) -> None:
    """Spend one short worker turn building or retiring a generation."""
    until = time.monotonic() + _BUDGET
    while time.monotonic() < until:
        try:
            async with db.edit(_BUDGET) as conn:
                if not await _batch(conn):
                    return
        except _Changed:
            return


@jobs.every(5)
async def _tick(db: Database) -> None:
    refresh.beside("speech", rebuild, db)
