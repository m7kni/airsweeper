"""List packet receptions from the search copy, without inspecting their bodies."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any, LiteralString

from psycopg import AsyncConnection
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.harvest.evidence import LOADER
from airsweeper.packet_protocols import registration
from airsweeper.viewer import content, paging, refresh
from airsweeper.viewer.api.items import _all, _flag, _Item, _placeless, protocol_summary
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
    (SELECT name FROM protocol WHERE id=e.protocol_id) AS type,
    CASE WHEN {_ENCRYPTED} THEN NULL ELSE encode(sha256(e.raw),'hex') END AS raw_hash,
    (SELECT q.scheme||'::'||q.value FROM event_party x JOIN party q ON q.id=x.party_id
        WHERE x.event_id=e.id
        ORDER BY CASE x.role WHEN 'device' THEN 0 WHEN 'sender' THEN 1 WHEN 'source' THEN 2
            WHEN 'address-0' THEN 3 WHEN 'address-1' THEN 4 WHEN 'address-2' THEN 5 ELSE 9 END,
            q.scheme,q.value LIMIT 1) AS primary_party,
    coalesce((SELECT json_agg(json_build_object('name',m.name,'value',m.value,'unit',m.unit)
        ORDER BY m.name) FROM measurement m WHERE m.event_id=e.id),'[]'::json) AS measurements"""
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


def _text_value(value: Any, name: str) -> str | None:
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


def _number(text: str) -> float:
    try:
        return float(text)
    except ValueError:
        return math.nan


def _like(text: str) -> str:
    return "%" + text.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _field_variants(value: str) -> list[Any]:
    variants: list[Any] = [value]
    if value in ("true", "false"):
        variants.append(value == "true")
    else:
        try:
            number = float(value)
        except ValueError:
            return variants
        if math.isfinite(number):
            variants.append(number)
            if number == int(number):
                variants.append(int(number))
    return list(dict.fromkeys(variants))


def _field_sql(values: Row, prefix: str, part: dict[str, Any]) -> str:
    name = part["name"]
    names = name.split(".")
    op = part["op"]
    if op == "=":
        tests = []
        for variant in _field_variants(str(part["value"])):
            for outer in ((), ("decoded",), ("facts",)):
                for leaf in (variant, [variant]):
                    nest: Any = leaf
                    for key in reversed((*outer, *names)):
                        nest = {key: nest}
                    param = f"{prefix}n{len(values)}"
                    values[param] = json.dumps(nest)
                    tests.append(f"e.fields @> %({param})s::jsonb")
        return f"(NOT {_ENCRYPTED} AND ({' OR '.join(tests)}))"
    edge = float(part["value"])
    param = f"{prefix}e{len(values)}"
    values[param] = edge
    number = f"{prefix}r{len(values)}"
    values[number] = r"^-?(0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]{1,3})?$"
    paths = []
    for keys in (names, ["decoded", *names], ["facts", *names]):
        path_param = f"{prefix}p{len(values)}"
        values[path_param] = keys
        paths.append(f"e.fields#>(%({path_param})s::text[])")
    tests = []
    for path in paths:
        tests.append(f"""EXISTS(SELECT FROM jsonb_array_elements(CASE jsonb_typeof({path})
            WHEN 'array' THEN {path} ELSE jsonb_build_array({path}) END) n(v)
            WHERE CASE jsonb_typeof(n.v)
            WHEN 'number' THEN n.v {op} to_jsonb(%({param})s::numeric)
            WHEN 'string' THEN CASE WHEN length(n.v#>>'{{}}')<=400 AND (n.v#>>'{{}}') ~ %({number})s
                THEN (n.v#>>'{{}}')::numeric {op} %({param})s::numeric ELSE false END
            ELSE false END)""")
    return f"(NOT {_ENCRYPTED} AND ({' OR '.join(tests)}))"


def _packet(row: Row) -> Row:
    # Keep the existing packet metadata and use the detail panel's disclosure rule for each
    # value. Raw bytes and decoder text are not part of this projection, even for clear rows.
    item = _Item(row, {"readings": row.get("measurements") or []})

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
        "primary_party": row.get("primary_party"), "raw_hash": row.get("raw_hash"),
        "summary": protocol_summary(item, mode, include_readings=True),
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


@dataclass(frozen=True, slots=True)
class _Query:
    given: str | None
    check: str | None
    tag: str | None
    sort: str
    filters: Row
    tolerance: float
    freq: str | None
    encrypted: str | None
    protection: str | None
    span: Filter
    words: str | None
    identity: str | None
    minimum: float | None
    field_parts: list[dict[str, Any]]

    @property
    def extras(self) -> tuple[Any, ...]:
        return (self.words, self.identity, self.minimum, self.field_parts)

    @property
    def has_extras(self) -> bool:
        return (
            self.words is not None
            or self.identity is not None
            or self.minimum is not None
            or bool(self.field_parts)
        )

    @property
    def has_filters(self) -> bool:
        return any(
            value is not None
            for value in (
                self.freq,
                self.encrypted,
                self.protection,
                self.tag,
                self.filters.get("receiver"),
                self.filters.get("payload_checked"),
            )
        )

    def scope(self) -> int | None:
        if self.sort == "newest" and not self.has_extras and not self.has_filters:
            return None
        selected = (
            self.sort,
            self.span.start,
            self.span.end,
            self.given,
            self.check,
            self.freq,
            self.encrypted,
            self.protection,
            self.tag,
            self.filters,
            self.tolerance,
            self.extras,
        )
        encoded = json.dumps(selected, default=str, sort_keys=True).encode()
        return int.from_bytes(hashlib.sha256(b"packet page\0" + encoded).digest()[:8], "big")


def _field_parts(asked: Mapping[str, Any]) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = []
    for key, raw_value in asked.items():
        if not key.startswith("field."):
            continue
        raw = key[6:]
        op = "="
        for sign in (">=", "<=", ">", "<"):
            if raw.endswith(sign):
                raw, op = raw[: -len(sign)], sign
                break
        if (
            not raw
            or len(raw) > 200
            or not all(c.isalnum() or c in "_.-" for c in raw)
            or any(part[:1].isdigit() for part in raw.split("."))
        ):
            raise Problem("bad_filter", "A field filter needs a field name.")
        if type(raw_value) in (int, float):
            raw_value = str(raw_value)
        if not isinstance(raw_value, str):
            raise Problem("bad_filter", "A field filter needs a short value.")
        value = raw_value.strip()
        if not value or len(value) > 256 or "\x00" in value:
            raise Problem("bad_filter", "A field filter needs a short value.")
        if op != "=":
            try:
                number = float(value)
            except ValueError:
                number = math.nan
            if not math.isfinite(number):
                raise Problem("bad_filter", "A numeric field filter needs a number.")
            value = number
        parts.append({"name": raw, "op": op, "value": value})
    if len(parts) > 10:
        raise Problem("bad_filter", "Use up to 10 field filters.")
    return parts


def _read_query(asked: Mapping[str, Any]) -> _Query:
    given = _text_value(asked.get("type"), "type")
    check = _text_value(asked.get("check"), "check")
    tag = _text_value(asked.get("tag"), "tag")
    words = _text_value(asked.get("q"), "q")
    identity = _text_value(asked.get("id"), "id")
    snr_min = _text_value(asked.get("snr_min"), "snr_min")
    field_parts = _field_parts(asked)
    minimum: float | None = None
    if snr_min is not None:
        minimum = _number(snr_min)
        if not math.isfinite(minimum):
            raise Problem("bad_filter", "Minimum SNR must be a number.")
    sort = _text_value(asked.get("sort"), "sort") or "newest"
    if sort not in _SORTS:
        raise Problem("bad_sort", "Choose newest, oldest, frequency or strongest.")
    if check not in (None, "passed", "failed", "none"):
        raise Problem("bad_check", "Check must be passed, failed or none.")
    filters: Row = {
        key: value
        for key in ("symbol_rate", "variant", "address", "path", "receiver", "payload_checked")
        if (value := _text_value(asked.get(key), key)) is not None
    }
    if filters.get("payload_checked") not in (None, *_CRC):
        raise Problem("bad_filter", "Choose a LoRa payload check: true, false, absent or unknown.")
    if "symbol_rate" in filters:
        rate = _number(filters["symbol_rate"])
        if not math.isfinite(rate) or rate <= 0:
            raise Problem("bad_rate", "Symbol rate must be a positive number.")
        filters["symbol_rate"] = rate
    tolerance = _number(_text_value(asked.get("tolerance"), "tolerance") or "0")
    if not math.isfinite(tolerance) or tolerance < 0:
        raise Problem("bad_rate", "Use a tolerance of zero or more baud.")
    freq = _text_value(asked.get("freq"), "freq")
    if freq is not None and (
        not freq.isascii() or not freq.isdecimal() or int(freq) > 9_999_999_999_999
    ):
        raise Problem("bad_filter", "Frequency must be a whole number of hertz.")
    encrypted = _text_value(asked.get("encrypted"), "encrypted")
    if encrypted not in (None, "true", "false"):
        raise Problem("bad_filter", "Encrypted must be true or false.")
    protection = _text_value(asked.get("protection"), "protection")
    if protection is not None and protection not in content.TIERS:
        raise Problem("bad_filter", "Protection must be one of the six tiers.")
    span_values = {
        key: value
        for key in ("from", "to")
        if (value := _text_value(asked.get(key), key)) is not None
    }
    span = Filter.read(span_values)
    return _Query(
        given=given,
        check=check,
        tag=tag,
        sort=sort,
        filters=filters,
        tolerance=tolerance,
        freq=freq,
        encrypted=encrypted,
        protection=protection,
        span=span,
        words=words,
        identity=identity,
        minimum=minimum,
        field_parts=field_parts,
    )


async def _prepare(conn: AsyncConnection, query: _Query) -> tuple[str, Row, list[Row]]:
    await _there(conn)
    types = await _all(
        conn,
        "SELECT id,name FROM protocol WHERE name=ANY(%(modes)s) ORDER BY name",
        {"modes": list(_TYPES)},
    )
    values: Row = {
        "start": query.span.start,
        "end": query.span.end,
        "check": query.check,
        "types": [r["id"] for r in types if not query.given or r["name"] == query.given],
        "meters": [r["id"] for r in types if r["name"] in METERS],
    }
    where: str = _WHERE
    if query.freq is not None:
        where = f"{where} AND e.freq_hz=%(freq)s"
        values["freq"] = int(query.freq)
    if query.encrypted is not None:
        where = f"{where} AND {_ENCRYPTED}=%(encrypted)s"
        values["encrypted"] = query.encrypted == "true"
    if query.protection is not None:
        where = f"{where} AND ({_PROTECTION})=%(protection)s"
        values["protection"] = query.protection
    if (receiver := query.filters.get("receiver")) is not None:
        where = f"{where} AND r.radio=%(receiver)s"
        values["receiver"] = receiver
    if query.tag is not None:
        if await refresh.existing(conn, "viewer.tag", "viewer.edit", "viewer.item") == {
            "viewer.tag",
            "viewer.edit",
            "viewer.item",
        }:
            where = f"{where} AND {_TAG}"
            values["tag"] = query.tag
        else:
            where = f"{where} AND FALSE"
    if query.words is not None:
        for word in query.words.split():
            param = f"q{len(values)}"
            values[param] = _like(word)
            where = f"""{where} AND NOT {_ENCRYPTED} AND (
                lower(coalesce(e.fields::text,'')) LIKE %({param})s ESCAPE '\\'
                OR EXISTS(SELECT FROM document d WHERE d.event_id=e.id
                    AND lower(d.text) LIKE %({param})s ESCAPE '\\')
                OR EXISTS(SELECT FROM protocol p WHERE p.id=e.protocol_id
                    AND lower(p.name) LIKE %({param})s ESCAPE '\\'))"""
    if query.identity is not None:
        scheme, network, who = "", "", query.identity
        if "::" in query.identity:
            pieces = query.identity.split("::", 1)
            from urllib.parse import unquote

            scheme, who = unquote(pieces[0]), unquote(pieces[1])
        elif query.identity.count(":") == 2:
            from urllib.parse import unquote

            parts = [unquote(part) for part in query.identity.split(":")]
            scheme, network, who = parts
        p_scheme = f"i{len(values)}"
        p_network = f"i{len(values) + 1}"
        p_who = f"i{len(values) + 2}"
        values[p_scheme] = scheme
        values[p_network] = network
        values[p_who] = who
        tests = [
            f"""EXISTS(SELECT FROM event_party x JOIN party p ON p.id=x.party_id
            WHERE x.event_id=e.id AND p.value=%({p_who})s
            AND (%({p_scheme})s='' OR p.scheme=%({p_scheme})s)
            AND (%({p_network})s='' OR p.network=%({p_network})s))"""
        ]
        if scheme == "":
            for key in ("address", "source", "destination", "talkgroup"):
                for outer in ((), ("decoded",), ("facts",)):
                    nest: Any = {key: who}
                    for level in reversed(outer):
                        nest = {level: nest}
                    param = f"i{len(values)}"
                    values[param] = json.dumps(nest)
                    tests.append(f"(NOT {_ENCRYPTED} AND e.fields @> %({param})s::jsonb)")
        where = f"{where} AND ({' OR '.join(tests)})"
    if query.minimum is not None:
        param = f"snr{len(values)}"
        values[param] = query.minimum
        where = f"{where} AND e.snr_db >= %({param})s"
    for part in query.field_parts:
        where = f"{where} AND {_field_sql(values, 'f', part)}"
    return where, values, types


async def packets(request: Request) -> JSONResponse:
    """List packets or their count, applying the same disclosure rules to both."""
    query = _read_query(request.query_params)
    counting = request.url.path.endswith("/count")
    scope = query.scope()
    async with request.app.state.db.read(2 if counting else 5) as conn:
        where, values, types = await _prepare(conn, query)
        if counting and not query.filters and not query.has_extras:
            return await _count(
                conn,
                where,  # ty: ignore[invalid-argument-type]  SQL from the packet filter builder
                values,
                metadata_only=query.freq is None
                and query.encrypted is None
                and query.protection is None
                and query.tag is None,
            )

        # The filtered count stops after a bounded read. A list cursor advances past
        # candidates that did not match the disclosed metadata, even on an empty page.
        after = request.query_params.get("after")
        clock = Clock(0.8)
        for _ in range(10):
            found = await _page(
                conn,
                after,
                query.sort,
                1000 if counting else 60,
                where,  # ty: ignore[invalid-argument-type]  SQL from the packet filter builder
                values,
                scope,
            )
            items = [
                row
                for raw in found.items
                if _matching(row := _packet(raw), query.filters, query.tolerance)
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
