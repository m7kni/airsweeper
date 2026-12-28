"""Fold the new transmissions of one load into each alert's unread summary."""

import asyncio
from uuid import UUID, uuid4

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from airsweeper.viewer import alerts, jobs, refresh, unknown, webhook, work_signals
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
        waiting = bool(jobs.settings and jobs.settings.alert_webhook)
        result = await alerts.evaluate(
            conn, Filter.read(filters), rule, follow=key, recording=recording, waiting=waiting
        )
        if not result["count"]:
            continue
        old = unread or {"count": 0, "items": []}
        summary = {
            "count": old["count"] + result["count"],
            "items": (result["items"] + old["items"])[: alerts.EXAMPLES],
            "marker": str(uuid4()),
        }
        pending = result["count"] if waiting else 0
        await conn.execute(
            "UPDATE viewer.follow SET unread=%s,pending=pending+%s WHERE id=%s",
            (Jsonb(summary), pending, key),
        )


async def _regroup(conn: AsyncConnection, key: UUID, unread: dict) -> None:
    """Recount unread calls and messages. Keep the receipts and any other matches."""
    # Resolve current row numbers from both public keys. Never reuse an event
    # number across loads. A missing item keeps its historical receipt.
    sql = f"""WITH hits AS MATERIALIZED (
        SELECT e.id,e.kind,e.t,a.key,a.recording,a.item,a.counted,a.waiting
        FROM viewer.alert_call a JOIN recording r ON r.uid=a.recording
        CROSS JOIN LATERAL (SELECT id,kind,t FROM event WHERE recording_id=r.id
            AND uid=left(a.key,32)::uuid AND event_key=a.key AND kind IN ('call','message') OFFSET 0) e
        WHERE a.follow=%(follow)s),
        {await alerts._copies(conn)},
        choices AS MATERIALIZED (
            SELECT *,row_number() OVER (PARTITION BY unit ORDER BY (id=unit) DESC,t,key,recording)=1 AS chosen,
                bool_and(waiting) OVER (PARTITION BY unit) AS pending FROM units),
        changed AS (
            UPDATE viewer.alert_call a SET counted=c.chosen,waiting=c.pending
            FROM choices c WHERE a.follow=%(follow)s AND a.recording=c.recording AND a.key=c.key
                AND (c.counted<>c.chosen OR c.waiting<>c.pending)
            RETURNING c.*)
        SELECT coalesce(sum(chosen::int-counted::int),0),
            coalesce(sum((chosen AND pending)::int-(counted AND waiting)::int),0),
            ARRAY(SELECT item FROM changed WHERE counted AND NOT chosen
                AND %(examples)s::jsonb @> jsonb_build_array(item)),
            ARRAY(SELECT item FROM choices WHERE chosen ORDER BY t DESC,key,recording LIMIT %(limit)s)
        FROM changed HAVING count(*)>0"""
    change = await (
        await conn.execute(
            sql.encode(),
            {
                "follow": key,
                "examples": Jsonb(unread["items"]),
                "limit": alerts.EXAMPLES,
            },
        )
    ).fetchone()
    if not change:
        return
    delta, pending, removed, chosen = change
    items = [item for item in unread["items"] if item not in removed]
    items += [item for item in chosen if item not in items]
    updated = {
        "count": unread["count"] + delta,
        "items": items[: alerts.EXAMPLES],
        "marker": str(uuid4()),
    }
    await conn.execute(
        "UPDATE viewer.follow SET unread=%s,pending=pending+%s WHERE id=%s",
        (Jsonb(updated), pending, key),
    )


@jobs.every(60)
async def notify(db: Database) -> None:
    """Claim a single digest before sending, so a restart cannot repeat it."""
    settings = jobs.settings
    async with db.edit(60) as conn:
        if not await refresh.existing(conn, "viewer.alert_call"):
            return
        # Take the same ordered locks as a load. A new alert created during
        # this check must keep its pending count for the next digest.
        rows = await conn.execute("""SELECT id,unread,EXISTS(
            SELECT FROM viewer.alert_call a WHERE a.follow=f.id) FROM viewer.follow f
            WHERE alert_on AND unread IS NOT NULL ORDER BY id FOR UPDATE""")
        current = await rows.fetchall()
        for key, unread, tracked in current:
            if tracked:
                await _regroup(conn, key, unread)
        if not current or not settings or not settings.alert_webhook:
            return
        rows = await conn.execute(
            """WITH due AS MATERIALIZED (
            SELECT id,pending FROM viewer.follow WHERE id=ANY(%s) AND pending>0),
        sent AS (UPDATE viewer.alert_call a SET waiting=false FROM due
            WHERE a.follow=due.id AND a.waiting)
            UPDATE viewer.follow f SET pending=0 FROM due WHERE f.id=due.id RETURNING due.pending""",
            ([key for key, _, _ in current],),
        )
        count = sum(n for (n,) in await rows.fetchall())
    if count:
        try:
            await asyncio.to_thread(webhook.send, settings.alert_webhook, count, "/#/alerts")
        except Exception:  # the worker still reports the error to stderr
            work_signals.work.count("alert.digests", outcome="failed")
            raise
        else:
            work_signals.work.count("alert.digests", outcome="sent")
