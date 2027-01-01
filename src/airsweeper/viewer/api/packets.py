"""List packet receptions from the search copy, without inspecting their bodies."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import replace
from typing import Any, LiteralString

from psycopg import AsyncConnection
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.harvest.evidence import LOADER
from airsweeper.packet_protocols import registration
from airsweeper.viewer import content, paging, refresh
from airsweeper.viewer.api.items import _all, _flag, _Item, _placeless
from airsweeper.viewer.api.search import _there
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.names import title
from airsweeper.viewer.query.filter import Filter
from airsweeper.viewer.query.walk import Clock
from airsweeper.viewer.refresh.devices import METERS, SECURED

Row = dict[str, Any]
# Include saved results even if this host lacks the optional reader.
_REGISTRY = registration()
_MESH = _REGISTRY.device_families["mesh"]
_AMATEUR = (
    "packet-300", "packet-2400", "packet-2400-j", "packet-4800", "packet-19200", "packet-38400",
)  # fmt: skip
_AX25 = (*_REGISTRY.ax25_modes, *_AMATEUR)
_TYPES = ("aprs", *_REGISTRY.packet_types, *_AMATEUR, "wmbus-c", "wmbus-t")
_SUMMARY = (
    "type",
    "factor",
    "coding_rate",
    "frame_bits",
    "modulation",
    "opcode",
    "medium",
    "manufacturer",
)
_ENCRYPTED: LiteralString = (
    f"(coalesce({content.MARKED},false) OR (e.protocol_id=ANY(%(meters)s) AND {SECURED}))"
)
_PROTECTION: LiteralString = content.protection_sql(_ENCRYPTED)
_HEADER_ONLY: LiteralString = content.header_only_sql(_ENCRYPTED)
_COLUMNS: LiteralString = f"""e.checked::text AS checked,{_ENCRYPTED} AS encrypted,
    {_PROTECTION} AS protection,{_HEADER_ONLY} AS header_only,{content.KEY_SOURCE} AS key_source,
    e.kind::text AS kind,e.fields,r.path,NULL AS mp3,r.radio AS receiver,e.freq_hz,e.snr_db,
    (SELECT name FROM protocol WHERE id=e.protocol_id) AS type"""
_WHERE: LiteralString = """e.kind IN ('frame','message') AND e.protocol_id=ANY(%(types)s)
    AND (%(check)s::check_state IS NULL OR e.checked=%(check)s)
    AND (%(start)s::timestamptz IS NULL OR e.t>=%(start)s)
    AND (%(end)s::timestamptz IS NULL OR e.t<%(end)s)"""
_TAG: LiteralString = """EXISTS (
    SELECT FROM viewer.item i JOIN viewer.edit d ON d.item=i.id AND d.kind='tag'
    JOIN viewer.tag g ON g.id::text=d.subject AND lower(g.name)=lower(%(tag)s)
    WHERE i.recording=r.uid AND i.key=e.event_key AND i.state='linked')"""
_SNR: LiteralString = """CASE WHEN e.snr_db>'-Infinity'::real AND e.snr_db<'Infinity'::real
    THEN e.snr_db ELSE '-Infinity'::real END"""
_SORTS = ("newest", "oldest", "frequency", "strongest")
_CRC = ("true", "false", "absent", "unknown")


def _text(request: Request, name: str) -> str | None:
    value = request.query_params.get(name, "").strip()
    if len(value) > 256 or "\x00" in value:
        raise Problem("bad_filter", f"{name} must be short text.")
    return value or None


def _number(text: str) -> float:
    try:
        return float(text)
    except ValueError:
        return math.nan


def _packet(row: Row) -> Row:
    # Keep the existing packet metadata and use the detail panel's disclosure rule for each
    # value. Raw bytes and decoder text are not part of this projection, even for clear rows.
    item = _Item(row, {})

    def shown(name: str, found: Any) -> Any:
        return _placeless(found) if item.hidden((name,), found) is None else None

    def value(*names: str) -> Any:
        for name in names:
            found = item.value(name)
            if found is not None:
                return shown(name, found)
        return None

    def label(*names: str) -> str | None:
        found = value(*names)
        return str(found) if type(found) in (str, int) else None

    mode = row["type"]
    # Packet decoders can call the wire rate "speed". For an APRS position that can be movement.
    rate = value("symbol_rate", "speed") if mode in _AX25 else value("symbol_rate")
    try:
        rate = None if isinstance(rate, bool) else float(rate)
    except TypeError, ValueError, OverflowError:
        rate = None
    routes_packets = mode in _AX25
    # Do not reveal whether a protected row stored a path.
    path_hidden = routes_packets and row["encrypted"] and not content.shows(("path",), [])
    path = value("path") if routes_packets and not path_hidden else None
    hops = (
        [hop for hop in path if isinstance(hop, str) and item.hidden(("path",), hop) is None]
        if isinstance(path, list)
        else []
    )
    payload = None
    if mode in _MESH:
        present = _flag(value("payload_crc_present"))
        checked = _flag(value("payload_checked"))
        # Present without a verified pass is not necessarily a failed CRC.
        payload = {"present": present, "passed": True if present and checked else None}
    summary: Row = {}
    if not row["encrypted"] and not item.partial:
        for name in _SUMMARY:
            found = value(name)
            if type(found) is str:
                summary[name] = found[:48]
            elif type(found) is int or (type(found) is float and math.isfinite(found)):
                summary[name] = found
    snr = row.get("snr_db")
    protection = row.get("protection")
    if protection is None:
        protection = content.protection(row.get("fields"), row["encrypted"])
    header_only = row.get("header_only")
    if header_only is None:
        header_only = content.header_only(row.get("fields"), row["encrypted"])
    key_source = row.get("key_source") or content.key_source(row.get("fields"))
    result = {
        "key": row["key"], "recording": row["recording"], "t": row["t"], "checked": row["checked"],
        "type": mode, "title": title(mode), "encrypted": row["encrypted"],
        "protection": protection, "header_only": header_only,
        "symbol_rate": rate if rate is not None and math.isfinite(rate) and rate > 0 else None,
        "variant": label("variant", "profile_hint"), "address": label("address", "destination"),
        "path": hops, "path_hidden": path_hidden, "payload_check": payload,
        "freq_hz": row.get("freq_hz"), "snr_db": snr if snr is not None and math.isfinite(snr) else None,
        "receiver": shown("radio", row.get("receiver")), "decoded_summary": summary,
    }  # fmt: skip
    if key_source is not None:
        result["key_source"] = key_source
    return result


def _payload_state(row: Row) -> str | None:
    check = row["payload_check"]
    if check is None:
        return None
    if check["passed"]:
        return "true"
    return {True: "false", False: "absent", None: "unknown"}[check["present"]]


def _matching(row: Row, filters: Row, tolerance: float) -> bool:
    for key, want in filters.items():
        if key == "symbol_rate":
            got = row[key]
            if got is None or abs(got - want) > tolerance:
                return False
        elif key == "path":
            if want not in row[key]:
                return False
        elif key == "payload_checked":
            if _payload_state(row) != want:
                return False
        elif row[key] != want:
            return False
    return True


def _expired() -> Problem:
    return Problem("list_expired", "This list has expired. Load it again from the start.", 410)


async def _page(
    conn: AsyncConnection,
    after: str | None,
    sort: str,
    limit: int,
    where: LiteralString,
    values: Row,
    scope: int | None,
) -> paging.Page:
    edge = paging._open(after) if after else None
    if edge and edge.document != scope:
        raise _expired()
    if sort == "newest":
        plain = paging._seal(replace(edge, document=None)) if edge and scope is not None else after
        page = await paging.page(
            conn, plain, limit=limit, where=where, params=values, columns=_COLUMNS
        )
        if scope is not None and page.after:
            following = paging._seal(replace(paging._open(page.after), document=scope))
            return replace(page, after=following)
        return page

    edge = edge or paging._Place(await paging.last_id(conn))
    start: LiteralString = "TRUE"
    order: LiteralString = "e.t DESC,e.uid DESC,r.uid DESC"
    earlier: LiteralString = "(e.t,e.uid,r.uid)<(%(t)s,%(uid)s,%(rec)s)"
    values = values | {
        "marker": edge.marker,
        "max": limit + 1,
        "t": edge.t,
        "uid": edge.uid,
        "rec": edge.recording,
    }
    if sort == "oldest":
        order = "e.t ASC,e.uid ASC,r.uid ASC"
        if after:
            start = "e.t>=%(t)s AND (e.t,e.uid,r.uid)>(%(t)s,%(uid)s,%(rec)s)"
    else:
        rank: LiteralString = "e.freq_hz" if sort == "frequency" else _SNR
        direction: LiteralString = "ASC" if sort == "frequency" else "DESC"
        order = f"({rank}) {direction},{order}"
        if after:
            # The old cursor already carries the complete item link. Recover its rank from
            # that exact reception. If a load withdrew it, the caller restarts rather than
            # getting a page from a different point in the order.
            found = await _all(conn, f"""SELECT {rank} AS rank FROM event e
                JOIN recording r ON r.id=e.recording_id
                WHERE e.t=%(t)s AND e.uid=%(uid)s AND r.uid=%(rec)s AND e.id<=%(marker)s""", values)  # fmt: skip
            if not found:
                raise _expired()
            values["rank"] = found[0]["rank"]
            if sort == "frequency":
                start = f"e.freq_hz>=%(rank)s AND (e.freq_hz>%(rank)s OR {earlier})"
            else:
                start = f"(({rank}),e.t,e.uid,r.uid)<(%(rank)s,%(t)s,%(uid)s,%(rec)s)"
    rows = await _all(conn, f"""SELECT e.event_key AS key,r.uid AS recording,e.t,e.uid AS _uid,{_COLUMNS}
        FROM event e JOIN recording r ON r.id=e.recording_id
        WHERE e.id<=%(marker)s AND ({where}) AND ({start}) ORDER BY {order} LIMIT %(max)s""", values)  # fmt: skip
    following = None
    if len(rows) > limit:
        rows = rows[:limit]
        last = rows[-1]
        following = paging._seal(
            paging._Place(edge.marker, last["t"], last["_uid"], last["recording"], scope)
        )
    for row in rows:
        row.update(t=paging.stamp(row["t"]), recording=row["recording"].hex)
    return paging.Page(rows, following, paging._seal(paging._Place(edge.marker)))


async def packets(request: Request) -> JSONResponse:
    """List packets or their count, applying the same disclosure rules to both."""
    given, check, tag = (_text(request, name) for name in ("type", "check", "tag"))
    sort = _text(request, "sort") or "newest"
    if sort not in _SORTS:
        raise Problem("bad_sort", "Choose newest, oldest, frequency or strongest.")
    if check not in (None, "passed", "failed", "none"):
        raise Problem("bad_check", "Check must be passed, failed or none.")
    filters: Row = {
        key: value
        for key in ("symbol_rate", "variant", "address", "path", "receiver", "payload_checked")
        if (value := _text(request, key)) is not None
    }
    if filters.get("payload_checked") not in (None, *_CRC):
        raise Problem("bad_filter", "Choose a LoRa payload check: true, false, absent or unknown.")
    if "symbol_rate" in filters:
        rate = _number(filters["symbol_rate"])
        if not math.isfinite(rate) or rate <= 0:
            raise Problem("bad_rate", "Symbol rate must be a positive number.")
        filters["symbol_rate"] = rate
    tolerance = _number(_text(request, "tolerance") or "0")
    if not math.isfinite(tolerance) or tolerance < 0:
        raise Problem("bad_rate", "Use a tolerance of zero or more baud.")
    freq = _text(request, "freq")
    if freq is not None and (
        not freq.isascii() or not freq.isdecimal() or int(freq) > 9_999_999_999_999
    ):
        raise Problem("bad_filter", "Frequency must be a whole number of hertz.")
    encrypted = _text(request, "encrypted")
    if encrypted not in (None, "true", "false"):
        raise Problem("bad_filter", "Encrypted must be true or false.")
    protection = _text(request, "protection")
    if protection is not None and protection not in content.TIERS:
        raise Problem("bad_filter", "Protection must be one of the six tiers.")
    span = Filter.read(
        {k: request.query_params[k] for k in ("from", "to") if k in request.query_params}
    )
    # Existing newest-first continuations remain readable with original filters. All
    # new selections bind the cursor to the requested order and filters before paging.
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
    counting = request.url.path.endswith("/count")
    async with request.app.state.db.read(2 if counting else 5) as conn:
        await _there(conn)
        types = await _all(
            conn,
            "SELECT id,name FROM protocol WHERE name=ANY(%(modes)s) ORDER BY name",
            {"modes": list(_TYPES)},
        )
        values: Row = {
            "start": span.start,
            "end": span.end,
            "check": check,
            "types": [r["id"] for r in types if not given or r["name"] == given],
            "meters": [r["id"] for r in types if r["name"] in METERS],
        }
        where = _WHERE
        if freq is not None:
            where = f"{where} AND e.freq_hz=%(freq)s"
            values["freq"] = int(freq)
        if encrypted is not None:
            where = f"{where} AND {_ENCRYPTED}=%(encrypted)s"
            values["encrypted"] = encrypted == "true"
        if protection is not None:
            where = f"{where} AND ({_PROTECTION})=%(protection)s"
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
                where = f"{where} AND {_TAG}"
                values["tag"] = tag
            else:
                where = f"{where} AND FALSE"
        if counting and not filters:
            return await _count(
                conn,
                where,
                values,
                metadata_only=freq is None and encrypted is None and protection is None and not tag,
            )

        # The filtered count stops after a bounded read. A list cursor advances past
        # candidates that did not match the disclosed metadata, even on an empty page.
        after = request.query_params.get("after")
        clock = Clock(0.8)
        for _ in range(10):
            found = await _page(conn, after, sort, 1000 if counting else 60, where, values, scope)
            items = [
                row for raw in found.items if _matching(row := _packet(raw), filters, tolerance)
            ]
            after = found.after
            if counting or items or not after or clock.left <= 0:
                break
    if counting:
        return JSONResponse({"count": len(items), "complete": found.after is None})
    return JSONResponse({"items": items, "after": found.after, "next": found.after,
        "types": [{"type": r["name"], "title": title(r["name"])} for r in types]})  # fmt: skip


async def _count(
    conn: AsyncConnection, where: LiteralString, values: Row, *, metadata_only: bool
) -> JSONResponse:
    # A newer loader publishes these counts in the same transaction as the events.
    if (
        metadata_only
        and not values["start"]
        and not values["end"]
        and len(await refresh.existing(conn, "radio.recording_activity", "radio.harvest_source"))
        == 2
        and not await _all(
            conn,
            """SELECT 1 FROM recording r LEFT JOIN harvest_source s
            ON s.recording_id=r.id WHERE coalesce(s.loader,0)<%(version)s LIMIT 1""",
            {"version": LOADER},
        )
    ):
        [row] = await _all(
            conn,
            """SELECT coalesce(sum(events),0)::bigint AS n
            FROM recording_activity WHERE kind IN ('frame','message')
            AND protocol_id=ANY(%(types)s) AND (%(check)s::check_state IS NULL
            OR checked=%(check)s)""",
            values,
        )
        return JSONResponse({"count": row["n"], "complete": True})
    join = "JOIN recording r ON r.id=e.recording_id" if "tag" in values else ""
    [row] = await _all(
        conn,
        f"""SELECT count(*) AS n FROM (SELECT FROM event e {join}
        WHERE {where} LIMIT {paging.COUNTED + 1}) seen""",
        values,
    )
    found = min(row["n"], paging.COUNTED)
    return JSONResponse({"count": found, "complete": row["n"] == found})


routes = [Route("/packets", packets), Route("/packets/count", packets)]
