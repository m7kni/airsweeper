"""Fold the new transmissions of one load into each alert's unread summary."""

import asyncio
from uuid import UUID, uuid4

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from airsweeper.viewer import alerts, jobs, refresh, unknown, webhook
from airsweeper.viewer.db import Database
from airsweeper.viewer.query import Filter
from airsweeper.viewer.refresh import receptions, rules, search_items


@refresh.step(alerts.STEP)
async def check(conn: AsyncConnection, recording: UUID) -> None:
    """Commit the matches with the load stamp. Never send a webhook in this transaction."""
    await refresh.hold_search(conn)
    rows = await conn.execute("""SELECT id,filters,alert,unread FROM viewer.follow
        WHERE alert_on ORDER BY id FOR UPDATE""")
    active = await rows.fetchall()
    if not active:
        return
    stamp = await refresh._stamp(conn, recording)
    if not stamp:
        return
    needs = [receptions.STEP, search_items.STEP, rules.STEP, "tunings", unknown.STEP]
    done = await conn.execute(
        """SELECT step FROM viewer_derived.loaded
        WHERE recording=%s AND stamp=%s AND step=ANY(%s)""",
        (recording, stamp, needs),
    )
    if done.rowcount != len(needs):
        raise RuntimeError("Waiting for the recording's search rows, tags and copy decisions.")
    for key, filters, rule, unread in active:
        result = await alerts.evaluate(
            conn, Filter.read(filters), rule, follow=key, recording=recording
        )
        if not result["count"]:
            continue
        old = unread or {"count": 0, "items": []}
        summary = {
            "count": old["count"] + result["count"],
            "items": (result["items"] + old["items"])[: alerts.EXAMPLES],
            "marker": str(uuid4()),
        }
        pending = result["count"] if jobs.settings and jobs.settings.alert_webhook else 0
        await conn.execute(
            "UPDATE viewer.follow SET unread=%s,pending=pending+%s WHERE id=%s",
            (Jsonb(summary), pending, key),
        )


@jobs.every(60)
async def notify(db: Database) -> None:
    """Claim a single digest before sending, so a restart cannot repeat it."""
    settings = jobs.settings
    if not settings or not settings.alert_webhook:
        return
    async with db.edit() as conn:
        rows = await conn.execute("""WITH due AS MATERIALIZED (
            SELECT id,pending FROM viewer.follow WHERE alert_on AND pending>0 ORDER BY id FOR UPDATE)
            UPDATE viewer.follow f SET pending=0 FROM due WHERE f.id=due.id RETURNING due.pending""")
        count = sum(n for (n,) in await rows.fetchall())
    if count:
        await asyncio.to_thread(webhook.send, settings.alert_webhook, count, "/#/alerts")
