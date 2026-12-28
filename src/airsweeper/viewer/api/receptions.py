"""Compare receptions of an item and keep a decision under their public identifiers."""

from __future__ import annotations

from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer import ids, receptions, refresh
from airsweeper.viewer.api.changes import body, tables
from airsweeper.viewer.api.items import place
from airsweeper.viewer.api.summary import _open
from airsweeper.viewer.edits import items, store
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.paging import stamp
from airsweeper.viewer.refresh.receptions import STEP

Row = dict[str, Any]


async def _matches(conn: AsyncConnection, request: Request) -> tuple[Row, list[Row]]:
    places, _ = await place(
        conn, ids.item(request.path_params["key"]), request.query_params.get("recording", "")
    )
    if len(places) != 1:
        raise Problem("several_items", "Say which recording to compare.", 409)
    [(key, recording)] = places
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(
            """SELECT e.id,e.kind::text AS kind,e.freq_hz FROM event e JOIN recording r ON r.id=e.recording_id
            WHERE e.uid=left(%(key)s,32)::uuid AND e.event_key=%(key)s AND r.uid=%(recording)s""",
            {"key": key, "recording": recording},
        )
        item = await cursor.fetchone()
        if not item:
            raise Problem("no_item", "This item is no longer here.", 404)
        if item["kind"] not in ("call", "message"):
            return item, []
        query = await receptions.links(conn, "SELECT %s::bigint")
        await cursor.execute((query + " ORDER BY ref").encode(), (item["id"],))
        return item, await cursor.fetchall()


def _ref(row: Row) -> Row:
    return {"key": row["key"], "recording": row["recording"].hex}


async def show(request: Request) -> JSONResponse:
    """Compare an item's receptions and the time recorded on its frequency, counting overlaps once."""
    async with _open(request) as conn:
        if not await receptions.available(conn):
            return JSONResponse({"available": False})
        item, rows = await _matches(conn, request)
        [(covered,)] = await (
            await conn.execute(
                """SELECT sum(extract(epoch FROM upper(t)-lower(t)))::float8
            FROM unnest((SELECT range_agg(span) FROM viewer_derived.recorded_band WHERE band @> %s::bigint)) t""",
                (item["freq_hz"],),
            )
        ).fetchall()
        state = await refresh.status(conn, STEP)
    first = rows[0] if rows else {}
    raw = item["kind"] == "frame"
    recordings = len({row["recording"] for row in rows}) or 1
    separate = first.get("separate")
    return JSONResponse(
        {
            **state,
            "available": True,
            "editable": bool(request.app.state.settings.edit_dsn),
            "raw": raw,
            "recordings": recordings,
            "receptions": len(rows) if separate else recordings,
            "transmissions": None if raw else len(rows) if separate else 1,
            "reason": first.get("reason"),
            "decided": first.get("decided", False),
            "covered_seconds": covered,
            "freq_hz": item["freq_hz"],
            "items": [
                {
                    **_ref(row),
                    "t": stamp(row["t"]),
                    "receiver": row["receiver"],
                    "freq_hz": row["freq_hz"],
                    "seconds": row["seconds"],
                    "snr_db": row["snr_db"],
                    "level_db": row["level_db"],
                    "preferred": bool(row["preferred"]),
                }
                for row in rows
            ],
        }
    )


async def choose(request: Request) -> JSONResponse:
    """Prefer, separate or reset the receptions the user was shown."""
    asked = await body(request)
    async with tables(request.app.state.db.edit()) as conn:
        await store.lock(conn)
        _, rows = await _matches(conn, request)
        if len(rows) < 2 or asked.get("items") != [_ref(row) for row in rows]:
            raise Problem(
                "changed_copies", "These receptions have changed. Open the item again.", 409
            )
        members = rows[0]["members"]
        choice = asked.get("choice")
        if choice == "reset":
            if previous := rows[0]["previous"]:
                # Clear shadowed choices too so a reset does not revive an older one.
                await conn.execute(
                    """DELETE FROM viewer.reception_choice WHERE members IN (
                        SELECT ARRAY(SELECT jsonb_array_elements_text(refs))
                        FROM jsonb_array_elements(%s) refs)""",
                    (Jsonb(previous),),
                )
        else:
            preferred = next((row["ref"] for row in rows if _ref(row) == choice), None)
            if not preferred and choice != "separate":
                raise Problem("bad_choice", "Choose one of these receptions or separate them.")
            # Remember these items in the edit store so the relinker can follow a reload.
            await items.locate(conn, [(row["key"], row["recording"]) for row in rows])
            await conn.execute(
                """INSERT INTO viewer.reception_choice(members,preferred) VALUES(%s,%s)
                ON CONFLICT(members) DO UPDATE SET preferred=excluded.preferred""",
                (members, preferred),
            )
    return JSONResponse({"saved": True})


routes = [
    Route("/items/{key}/receptions", show),
    Route("/items/{key}/receptions", choose, methods=["POST"]),
]
