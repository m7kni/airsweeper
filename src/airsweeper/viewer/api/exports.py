"""Write items to a file, watch it and fetch it. Cancel it with /jobs/ID/cancel."""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Any

from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from airsweeper.viewer import content, export, refresh
from airsweeper.viewer.api import packets as packet_list
from airsweeper.viewer.api.changes import _uuid, body, tables
from airsweeper.viewer.api.items import _all
from airsweeper.viewer.edits.store import copy_there
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.query import Filter

_CHECK_SECONDS = 60  # the check of a very long list, before its file is sent


async def make(request: Request) -> JSONResponse:
    """Start an export. Give "format", csv or json, and a frozen list as "selection" or "items".

    Each of "items" has its whole key and its recording. The file has one row for each item.
    """
    asked = await body(request)
    if unknown := asked.keys() - {"format", "selection", "items"}:
        raise Problem("bad_export", f"An export has no part called {', '.join(sorted(unknown))}.")
    if ("selection" in asked) == ("items" in asked):
        raise Problem("bad_export", "Give either a selection or items.")
    # The write check has compared it with the host that was asked, which is an allowed one.
    base = request.headers["origin"].rstrip("/")
    async with tables(request.app.state.db.edit()) as conn:
        if not await copy_there(conn):
            raise Problem("no_copy", "The search copy is not there now.", 503, retry=True)
        if "items" in asked:
            selection = await export.fix(conn, asked["items"])
        else:
            selection = _uuid(asked["selection"])
        settings = request.app.state.settings
        number = await export.start(conn, settings, asked.get("format"), selection, base)
        return JSONResponse(await export.show(conn, number), 202)


_PACKET_KEYS = frozenset(
    """sort type check tag symbol_rate tolerance variant address path receiver payload_checked
    freq encrypted protection from to""".split()  # noqa: SIM905 - easier to read
)


def _packet_text(asked: dict[str, Any], name: str) -> str | None:
    value = asked.get(name)
    if value is None:
        return None
    if not isinstance(value, str):
        if type(value) in (int, float):
            value = str(value)
        else:
            raise Problem("bad_filter", f"{name} must be text.")
    value = value.strip()
    if len(value) > 256 or "\x00" in value:
        raise Problem("bad_filter", f"{name} must be short text.")
    return value or None


async def freeze_packets(request: Request) -> JSONResponse:
    """Write down every packet that matches these packet filters, for an export."""
    asked = await body(request)
    if unknown := asked.keys() - _PACKET_KEYS:
        raise Problem("bad_filter", f"Packets have no filter called {', '.join(sorted(unknown))}.")
    given = _packet_text(asked, "type")
    check = _packet_text(asked, "check")
    tag = _packet_text(asked, "tag")
    sort = _packet_text(asked, "sort") or "newest"
    if sort not in packet_list._SORTS:
        raise Problem("bad_sort", "Choose newest, oldest, frequency or strongest.")
    if check not in (None, "passed", "failed", "none"):
        raise Problem("bad_check", "Check must be passed, failed or none.")
    filters: dict[str, Any] = {}
    for key in ("symbol_rate", "variant", "address", "path", "receiver", "payload_checked"):
        if (value := _packet_text(asked, key)) is not None:
            filters[key] = value
    if filters.get("payload_checked") not in (None, *packet_list._CRC):
        raise Problem("bad_filter", "Choose a LoRa payload check: true, false, absent or unknown.")
    if "symbol_rate" in filters:
        rate = packet_list._number(filters["symbol_rate"])
        if not (rate > 0 and rate < float("inf")):
            raise Problem("bad_rate", "Symbol rate must be a positive number.")
        filters["symbol_rate"] = rate
    tolerance = packet_list._number(_packet_text(asked, "tolerance") or "0")
    if not (tolerance >= 0 and tolerance < float("inf")):
        raise Problem("bad_rate", "Use a tolerance of zero or more baud.")
    freq = _packet_text(asked, "freq")
    if freq is not None and (
        not freq.isascii() or not freq.isdecimal() or int(freq) > 9_999_999_999_999
    ):
        raise Problem("bad_filter", "Frequency must be a whole number of hertz.")
    encrypted = _packet_text(asked, "encrypted")
    if encrypted not in (None, "true", "false"):
        raise Problem("bad_filter", "Encrypted must be true or false.")
    protection = _packet_text(asked, "protection")
    if protection is not None and protection not in content.TIERS:
        raise Problem("bad_filter", "Protection must be one of the six tiers.")
    span = Filter.read(
        {key: value for key in ("from", "to") if (value := _packet_text(asked, key)) is not None}
    )
    scope = None
    if sort != "newest" or any(
        (freq, encrypted, protection, tag, filters.get("receiver"), filters.get("payload_checked"))
    ):
        selected = (
            sort,
            span.start,
            span.end,
            given,
            check,
            freq,
            encrypted,
            protection,
            tag,
            filters,
            tolerance,
        )
        encoded = json.dumps(selected, default=str, sort_keys=True).encode()
        scope = int.from_bytes(hashlib.sha256(b"packet page\0" + encoded).digest()[:8], "big")
    async with tables(request.app.state.db.edit()) as conn:
        if not await copy_there(conn):
            raise Problem("no_copy", "The search copy is not there now.", 503, retry=True)
        await packet_list._there(conn)
        types = await _all(
            conn,
            "SELECT id,name FROM protocol WHERE name=ANY(%(modes)s) ORDER BY name",
            {"modes": list(packet_list._TYPES)},
        )
        values: dict[str, Any] = {
            "start": span.start,
            "end": span.end,
            "check": check,
            "types": [r["id"] for r in types if not given or r["name"] == given],
            "meters": [r["id"] for r in types if r["name"] in packet_list.METERS],
        }
        where = packet_list._WHERE
        if freq is not None:
            where = f"{where} AND e.freq_hz=%(freq)s"
            values["freq"] = int(freq)
        if encrypted is not None:
            where = f"{where} AND {packet_list._ENCRYPTED}=%(encrypted)s"
            values["encrypted"] = encrypted == "true"
        if protection is not None:
            where = f"{where} AND ({packet_list._PROTECTION})=%(protection)s"
            values["protection"] = protection
        if receiver := filters.get("receiver"):
            where = f"{where} AND r.radio=%(receiver)s"
            values["receiver"] = receiver
        if tag:
            if await refresh.existing(conn, "viewer.tag", "viewer.edit", "viewer.item") == {
                "viewer.tag",
                "viewer.edit",
                "viewer.item",
            }:
                where = f"{where} AND {packet_list._TAG}"
                values["tag"] = tag
            else:
                where = f"{where} AND FALSE"
        keys: list[str] = []
        recs: list[str] = []
        after = None
        while True:
            found = await packet_list._page(conn, after, sort, 1000, where, values, scope)
            for raw in found.items:
                row = packet_list._packet(raw)
                if packet_list._matching(row, filters, tolerance):
                    keys.append(row["key"])
                    recs.append(row["recording"])
                    if len(keys) > export.MOST_ITEMS:
                        raise Problem(
                            "too_many",
                            f"This list has more than {export.MOST_ITEMS:,} packets. Choose more filters.",
                            409,
                        )
            after = found.after
            if not after:
                break
        made = await (
            await conn.execute(
                """WITH made AS (INSERT INTO viewer.selection(items) VALUES(%s) RETURNING id),
                put AS (INSERT INTO viewer.selection_item(selection,place,key,recording)
                    SELECT made.id,w.n,w.key,w.recording::uuid
                    FROM made,unnest(%s::text[],%s::text[]) WITH ORDINALITY w(key,recording,n))
                SELECT id FROM made""",
                (len(keys), keys, recs),
            )
        ).fetchone()
        assert made
    return JSONResponse({"selection": str(made[0]), "items": len(keys)})


async def show(request: Request) -> JSONResponse:
    """Show how far an export is. "file" is its address once it is whole."""
    async with tables(request.app.state.db.read()) as conn:
        return JSONResponse(await export.show(conn, request.path_params["id"]))


async def _ready(request: Request) -> dict[str, Any]:
    """What a download needs, or the reason why it may not start."""
    async with tables(request.app.state.db.read(_CHECK_SECONDS)) as conn:
        return await export.ready(conn, request.app.state.settings, request.path_params["id"])


async def check(request: Request) -> JSONResponse:
    """Say whether a download may start now. A page can show the reason if it may not."""
    return JSONResponse(await _ready(request))


async def file(request: Request) -> Response:
    """Download a finished export. This makes the same check itself, just before it starts."""
    found = await _ready(request)
    settings, number = request.app.state.settings, request.path_params["id"]
    path = await asyncio.to_thread(export.path, settings, number, found["format"])
    return FileResponse(
        path,
        media_type=export.FORMATS[found["format"]],
        filename=found["name"],
        headers={"cache-control": "no-store"},
    )


routes = [
    Route("/exports", make, methods=["POST"]),
    Route("/exports/packets", freeze_packets, methods=["POST"]),
    Route("/exports/{id:uuid}", show),
    Route("/exports/{id:uuid}/check", check),
    Route("/exports/{id:uuid}/file", file),
]
