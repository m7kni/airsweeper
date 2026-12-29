"""Fold the new transmissions of one load into each alert's unread summary."""

import sys
from datetime import timedelta
from functools import partial
from uuid import UUID, uuid4

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from airsweeper.viewer import alert_delivery, alerts, jobs, refresh, unknown, webhook, work_signals
from airsweeper.viewer.db import Database
from airsweeper.viewer.edits import store
from airsweeper.viewer.query import Filter
from airsweeper.viewer.refresh import receptions, rules, search_items

__all__ = ["check", "deliver", "notify", "webhook"]


@refresh.step(
    alerts.STEP, depends=(receptions.STEP, search_items.STEP, rules.STEP, "tunings", unknown.STEP)
)
async def check(conn: AsyncConnection, recording: UUID) -> None:
    """Commit the matches with the load stamp. Never send a webhook in this transaction."""
    await store.lock(conn)  # take the same locks, in order, as saving an alert
    await refresh.hold_search(conn)
    rows = await conn.execute("""SELECT id,filters,alert,unread FROM viewer.follow
        WHERE alert_on ORDER BY id FOR UPDATE""")
    active = await rows.fetchall()
    if not active:
        return
    stamp = await refresh._stamp(conn, recording)
    if not stamp:
        return
    for key, filters, rule, unread in active:
        waiting = bool(jobs.settings and jobs.settings.listeners)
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


async def _choices(conn: AsyncConnection) -> str:
    # Resolve current row numbers from both public keys. Never reuse an event
    # number across loads. A missing item keeps its historical receipt.
    return f"""WITH hits AS MATERIALIZED (
        SELECT e.id,e.kind,e.t,a.key,a.recording,a.item,a.counted,a.waiting
        FROM viewer.alert_call a JOIN recording r ON r.uid=a.recording
        CROSS JOIN LATERAL (SELECT id,kind,t FROM event WHERE recording_id=r.id
            AND uid=left(a.key,32)::uuid AND event_key=a.key AND kind IN ('call','message') OFFSET 0) e
        WHERE a.follow=%(follow)s),
        {await alerts._copies(conn)},
        choices AS MATERIALIZED (
            SELECT *,row_number() OVER (PARTITION BY unit ORDER BY (id=unit) DESC,t,key,recording)=1 AS chosen,
                bool_and(waiting) OVER (PARTITION BY unit) AS pending FROM units)"""


async def _due(conn: AsyncConnection, *, sending: bool) -> bool:
    """Avoid writing row locks for an unchanged inbox. Recheck under lock before sending."""
    rows = await conn.execute("""SELECT id,pending,EXISTS(
        SELECT FROM viewer.alert_call a WHERE a.follow=f.id) FROM viewer.follow f
        WHERE alert_on AND unread IS NOT NULL""")
    for key, pending, tracked in await rows.fetchall():
        if sending and pending:
            return True
        if tracked:
            query = f"""{await _choices(conn)}
                SELECT FROM choices WHERE counted<>chosen OR waiting<>pending LIMIT 1"""
            if await (await conn.execute(query.encode(), {"follow": key})).fetchone() is not None:
                return True
    return False


async def _regroup(conn: AsyncConnection, key: UUID, unread: dict) -> None:
    """Recount unread calls and messages. Keep the receipts and any other matches."""
    sql = f"""{await _choices(conn)}, changed AS (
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
    """Move pending counts into one digest atomically, then try a delivery."""
    settings = jobs.settings
    async with db.edit(60) as conn:
        if not await refresh.existing(conn, "viewer.alert_call"):
            return
        if not await _due(conn, sending=bool(settings and settings.listeners)):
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
        if not current or not settings or not settings.listeners:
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
        if not count:
            return
        for listener in settings.listeners:
            await conn.execute(
                "INSERT INTO viewer.alert_delivery(target,count) VALUES(%s,%s)",
                (alert_delivery.target(listener.url), count),
            )
    await deliver(db)


async def _claim(db: Database, target: bytes) -> alert_delivery.Claim | None:
    async with db.edit() as conn:
        row = await (
            await conn.execute(
                """UPDATE viewer.alert_delivery SET token=%s,due=now()+interval '1 minute'
            WHERE id=(SELECT id FROM viewer.alert_delivery WHERE target=%s AND due<=now()
                ORDER BY due,id LIMIT 1 FOR UPDATE SKIP LOCKED)
            RETURNING token,count,failures""",
                (uuid4(), target),
            )
        ).fetchone()
        return alert_delivery.Claim(*row) if row else None


async def _finish(db: Database, token: UUID, delay: timedelta | None) -> None:
    # A late reply from an earlier lease must not consume a newer claim.
    async with db.edit() as conn:
        if delay is None:
            await conn.execute("DELETE FROM viewer.alert_delivery WHERE token=%s", (token,))
        else:
            await conn.execute(
                """UPDATE viewer.alert_delivery SET token=NULL,failures=failures+1,
                    due=now()+%s WHERE token=%s""",
                (delay, token),
            )


@jobs.every(15)
async def deliver(db: Database) -> None:
    """Retry independently of the inbox, even when there are no new matches."""

    async def finish(token: UUID, delay: timedelta | None) -> None:
        # Count the listener's reply even if acknowledging the lease fails.
        try:
            await _finish(db, token, delay)
        finally:
            work_signals.work.count("alert.digests", outcome="sent" if delay is None else "failed")
        if delay is not None:
            print(
                "viewer worker: alert digest delivery failed, will retry",
                file=sys.stderr,
                flush=True,
            )

    settings = jobs.settings
    if settings:
        for listener in settings.listeners:
            await alert_delivery.deliver_one(partial(_claim, db), finish, url=listener)
