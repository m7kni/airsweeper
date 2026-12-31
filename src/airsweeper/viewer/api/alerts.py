"""Alert conditions on follows. Only an explicit mark advances the shared inbox."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer import alert_delivery, alerts, ids, refresh, rules, unknown
from airsweeper.viewer.api import follows
from airsweeper.viewer.api.changes import _uuid, body, tables
from airsweeper.viewer.api.search import _filter
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.query import Filter

_MISSING = "This alert is no longer available."


def _revision(name: str, filters: dict, rule: dict, enabled: bool) -> str:
    # Stopping Following, marking read and receiving a match do not edit the alert.
    return hashlib.sha256(rules._fingerprint([name, filters, rule, enabled])).hexdigest()


async def index(request: Request) -> JSONResponse:
    """List alerts with their unread and seen summaries. Reading marks nothing."""
    async with tables(request.app.state.db.read()) as conn:
        rows = await conn.execute("""SELECT id,name,listed,filters,alert,alert_on,unread,seen
            FROM viewer.follow WHERE alert IS NOT NULL ORDER BY lower(name),id""")
        now = datetime.now(UTC)
        found = [
            {
                "id": str(key),
                "name": name,
                "listed": listed,
                "filter": filters,
                **rule,
                "revision": _revision(name, filters, rule, enabled),
                "enabled": enabled,
                "unread": unread,
                "seen": seen,
            }
            async for key, name, listed, filters, rule, enabled, unread, seen in rows
        ]
        for entry in found:
            if (until := entry.get("snoozed_until")) and datetime.fromisoformat(until) <= now:
                del entry["snoozed_until"]
        age = await refresh.status(conn, alerts.STEP)
        settings = request.app.state.settings
        delivery = None
        if settings.listeners and settings.edit_dsn:
            targets = [alert_delivery.target(listener.url) for listener in settings.listeners]
            [(queued, retrying)] = await (
                await conn.execute(
                    "SELECT count(*),count(*) FILTER (WHERE failures>0) FROM viewer.alert_delivery WHERE target=ANY(%s)",
                    (targets,),
                )
            ).fetchall()
            delivery = {"targets": len(targets), "queued": queued, "retrying": retrying}
    return JSONResponse(
        {"alerts": found, "writable": bool(settings.edit_dsn), "delivery": delivery, **age}
    )


async def test_delivery(request: Request) -> JSONResponse:
    """Queue a zero-count test. The browser cannot supply URLs or content."""
    if await body(request):
        raise Problem("bad_test", "A test delivery takes no options.")
    listeners = request.app.state.settings.listeners
    if not listeners:
        raise Problem("disabled", "Alert delivery is off.")
    async with tables(request.app.state.db.edit()) as conn:
        for listener in listeners:
            await conn.execute(
                "INSERT INTO viewer.alert_delivery(target,count) VALUES(%s,0)",
                (alert_delivery.target(listener.url),),
            )
    return JSONResponse({})


async def count(request: Request) -> JSONResponse:
    """Count unread summaries for the navigation badge without running any searches."""
    async with request.app.state.db.read() as conn:
        if not await refresh.existing(conn, "viewer.alert_key"):
            return JSONResponse({"unread": 0})
        [(n,)] = await (
            await conn.execute(
                "SELECT count(*) FROM viewer.follow WHERE alert_on AND unread IS NOT NULL"
            )
        ).fetchall()
    return JSONResponse({"unread": n})


async def _run(request: Request, *, save: bool) -> JSONResponse:
    asked = await body(request)
    if save and not isinstance(asked.get("token"), str):
        raise rules.stale()
    editing = "edit" in asked
    if editing and "follow" in asked:
        raise rules.stale()
    existing = _uuid(asked["follow"]) if "follow" in asked else None
    if editing:
        existing = _uuid(asked["edit"])
    key = existing or uuid4()
    db = request.app.state.db
    async with tables(db.edit(25) if save else db.read(25)) as conn:
        if save:
            await rules.hold(conn)
        previous = None
        enabled = True
        listed = False
        if existing:
            query = """SELECT name,filters,alert,alert_on,listed FROM viewer.follow WHERE id=%s"""
            rows = await conn.execute((query + (" FOR UPDATE" if save else "")).encode(), (key,))
            if not (row := await rows.fetchone()):
                raise Problem("gone", _MISSING, 404)
            name, filters, previous, enabled, listed = row
            if editing:
                if not previous or asked.get("revision") != _revision(
                    name, filters, previous, enabled
                ):
                    raise rules.stale()
            elif enabled:
                raise Problem("already_on", "This follow already has an alert.", 409)
        if existing and (not editing or listed):
            given = Filter.read(filters)
            if editing:
                if asked.get("name", name) != name or "search" in asked:
                    raise Problem("shared", "The follow sets this alert's name and search.")
                rule = alerts.condition(asked)
            else:
                rule = previous or alerts.condition(asked)
                rule.pop("snoozed_until", None)
        else:
            name = asked.get("name")
            if not isinstance(name, str) or not name.strip() or len(name) > 120:
                raise Problem("bad_name", "Give the alert a name of up to 120 characters.")
            name = name.strip()
            if asked.get("when") == "similar" and "source" in asked:
                source = asked["source"]
                if not isinstance(source, dict):
                    raise Problem("bad_item", "Choose an unknown signal.")
                rows = await conn.execute(
                    f"""SELECT coalesce({unknown.CHOICE},u.family) FROM viewer_derived.unknown_signal u
                    WHERE u.recording=%s AND u.key=%s""",
                    (ids.recording(str(source.get("recording"))), ids.item(str(source.get("key")))),
                )
                if not (family := await rows.fetchone()):
                    raise Problem(
                        "no_group", "This signal has no group yet. Choose a channel instead."
                    )
                asked["group"] = str(family[0])
            rule = alerts.condition(asked)
            search = asked.get("search", {})
            if not isinstance(search, dict) or search.keys() - {"q", "filter", "mode", "zone"}:
                raise Problem("bad_filter", "Give a search for the alert.")
            given, _ = _filter(search)
            if not given.json() and rule["when"] in ("identity", "group", "protocol"):
                given = Filter(routine=True)
            if not given.json() and rule["when"] == "match":
                raise Problem("bad_filter", "Choose a search or another condition first.")
        if editing and previous and "snoozed_until" in previous:
            rule["snoozed_until"] = previous["snoozed_until"]
        if save:
            if not existing:
                await follows.room(conn)
                await conn.execute(
                    """INSERT INTO viewer.follow(id,name,filters,revision,listed)
                    VALUES(%s,%s,%s,%s,false)""",
                    (key, name, Jsonb(given.json()), uuid4()),
                )
            await conn.execute(
                "UPDATE viewer.follow SET name=%s,filters=%s,alert=%s,alert_on=%s WHERE id=%s",
                (name, Jsonb(given.json()), Jsonb(rule), enabled if editing else True, key),
            )
        result = await alerts.evaluate(conn, given, rule, follow=key if save else None)
        token = hashlib.sha256(
            rules._fingerprint(
                [existing, name, given.json(), rule, result]
                + ([asked["revision"]] if editing else [])
            )
        ).hexdigest()
        if save and token != asked.get("token"):
            raise rules.stale()
    if save:
        return JSONResponse({"id": str(key)})
    return JSONResponse({"token": token, "count": result["count"], "items": result["items"]})


async def preview(request: Request) -> JSONResponse:
    """Count historical transmissions and show examples before enabling an alert."""
    return await _run(request, save=False)


async def save(request: Request) -> JSONResponse:
    """Enable a previewed alert. Remember existing matches without notifying."""
    return await _run(request, save=True)


async def seen(request: Request) -> JSONResponse:
    """Mark only the unread summary that was shown. Refresh on a stale marker."""
    marker = _uuid((await body(request)).get("marker"))
    async with tables(request.app.state.db.edit()) as conn:
        rows = await conn.execute(
            """UPDATE viewer.follow SET seen=unread,unread=NULL,pending=0
            WHERE id=%s AND unread->>'marker'=%s AND alert_on RETURNING id""",
            (request.path_params["id"], str(marker)),
        )
        if not await rows.fetchone():
            raise Problem(
                "stale", "New matches or another browser changed this alert. Refresh it.", 409
            )
        await conn.execute(
            "DELETE FROM viewer.alert_call WHERE follow=%s", (request.path_params["id"],)
        )
    return JSONResponse({})


async def _lock_current(
    conn: AsyncConnection, key: UUID, revision: object, *, allow_disabled: bool = False
) -> dict:
    rows = await conn.execute(
        """SELECT name,filters,alert,alert_on FROM viewer.follow
        WHERE id=%s AND alert IS NOT NULL AND (alert_on OR %s) FOR UPDATE""",
        (key, allow_disabled),
    )
    row = await rows.fetchone()
    if not row or revision != _revision(*row):
        raise rules.stale()
    return row[2]


async def snooze(request: Request) -> JSONResponse:
    """Silence future matches for a fixed interval. Zero resumes immediately."""
    asked = await body(request)
    minutes = asked.get("minutes")
    if type(minutes) is not int or not 0 <= minutes <= 525600:
        raise Problem("bad_snooze", "Choose a snooze of 0 to 525600 whole minutes.")
    key = request.path_params["id"]
    async with tables(request.app.state.db.edit()) as conn:
        rule = await _lock_current(conn, key, asked.get("revision"))
        if minutes:
            rule["snoozed_until"] = (datetime.now(UTC) + timedelta(minutes=minutes)).isoformat()
        else:
            rule.pop("snoozed_until", None)
        await conn.execute(
            "UPDATE viewer.follow SET alert=%s,pending=0 WHERE id=%s", (Jsonb(rule), key)
        )
        await conn.execute(
            "UPDATE viewer.alert_call SET waiting=false WHERE follow=%s AND waiting", (key,)
        )
    return JSONResponse({})


async def _turn_off(conn: AsyncConnection, key: UUID) -> None:
    await conn.execute(
        "UPDATE viewer.follow SET alert_on=false,alert=alert-'snoozed_until',pending=0 WHERE id=%s",
        (key,),
    )
    await conn.execute(
        "UPDATE viewer.alert_call SET waiting=false WHERE follow=%s AND waiting", (key,)
    )


async def off(request: Request) -> JSONResponse:
    """Pause this alert without losing its receipts or changing Following."""
    async with tables(request.app.state.db.edit()) as conn:
        await _turn_off(conn, request.path_params["id"])
    return JSONResponse({})


async def off_if_current(request: Request) -> JSONResponse:
    """Turn off an alert only if it still matches the supplied revision."""
    asked = await body(request)
    key = request.path_params["id"]
    async with tables(request.app.state.db.edit()) as conn:
        await _lock_current(conn, key, asked.get("revision"), allow_disabled=True)
        await _turn_off(conn, key)
    return JSONResponse({})


async def remove(request: Request) -> JSONResponse:
    """Remove the alert and its receipts, keeping any original follow."""
    key = request.path_params["id"]
    async with tables(request.app.state.db.edit()) as conn:
        # Read listed only after taking the same row lock as follows.remove.
        rows = await conn.execute("SELECT listed FROM viewer.follow WHERE id=%s FOR UPDATE", (key,))
        if row := await rows.fetchone():
            if row[0]:
                await conn.execute(
                    """UPDATE viewer.follow SET alert=NULL,alert_on=false,unread=NULL,seen=NULL,pending=0
                    WHERE id=%s""",
                    (key,),
                )
                await conn.execute("DELETE FROM viewer.alert_call WHERE follow=%s", (key,))
                await conn.execute("DELETE FROM viewer.alert_key WHERE follow=%s", (key,))
            else:
                await conn.execute("DELETE FROM viewer.follow WHERE id=%s", (key,))
    return JSONResponse({})


routes = [
    Route("/alerts", index),
    Route("/alerts/count", count),
    Route("/alerts/test", test_delivery, methods=["POST"]),
    Route("/alerts/preview", preview, methods=["POST"]),
    Route("/alerts/save", save, methods=["POST"]),
    Route("/alerts/{id:uuid}/seen", seen, methods=["POST"]),
    Route("/alerts/{id:uuid}/snooze", snooze, methods=["POST"]),
    Route("/alerts/{id:uuid}/off", off, methods=["POST"]),
    Route("/alerts/{id:uuid}/off-if-current", off_if_current, methods=["POST"]),
    Route("/alerts/{id:uuid}", remove, methods=["DELETE"]),
]
