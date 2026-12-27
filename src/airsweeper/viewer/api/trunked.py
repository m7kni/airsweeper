"""Trunked activity, counted from the same filter and marker as the frame and timeline pages."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, LiteralString

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer import paging
from airsweeper.viewer.api.summary import _name, _open, _rows
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.ids import Identity
from airsweeper.viewer.paging import stamp
from airsweeper.viewer.query.filter import Filter, Who
from airsweeper.viewer.query.match import Match, Person, Term
from airsweeper.viewer.query.walk import Clock, Place, walk
from airsweeper.viewer.refresh import trunked as hours
from airsweeper.viewer.refresh.identities import WHAT

# The voice and packet readers can give the same system different protocol names.
_SYSTEMS = {
    "DMR": ("dmr", "dmr-lrrp", "dmr-tier3"),
    "NXDN": ("nxdn", "nxdn-data", "nxdn48", "nxdn96"),
    "TETRA": ("tetra", "tetra-data"),
    "MPT 1327": ("mpt", "mpt1327"),
    "P25": ("p25", "p25p1", "p25p2", "p25-data", "p25-control"),
    "EDACS": ("edacs", "provoice"),
    "SmartNet": ("smartnet",),
}
_PROTOCOLS = {protocol: system for system, protocols in _SYSTEMS.items() for protocol in protocols}
# Voice calls keep the stored mode in their identity schemes too.
_GROUP: LiteralString = """p.scheme IN ('dmr-group','nxdn-group','nxdn48-group','nxdn96-group',
    'p25-group','tetra-group','mpt-group','idas-group','edacs-group','smartnet-group')"""
_RADIO: LiteralString = """p.scheme IN ('dmr-radio','nxdn-radio','nxdn48-radio','nxdn96-radio',
    'p25-radio','tetra-ssi','tetra-tsi','mpt-radio','idas-radio','edacs-radio','smartnet-radio')"""
_WHO: LiteralString = f"({_GROUP} OR {_RADIO})"
_SEND: LiteralString = f"x.role IN ('sender','source') AND {_RADIO}"
_RECEIVE: LiteralString = "x.role IN ('receiver','destination','group')"

# Only structural signalling metadata is queried. Text, bytes and arbitrary decoder fields all
# stay with item detail, including when a particular frame is encrypted or otherwise withheld.
_CALL_SLOT: LiteralString = "(SELECT slot::text FROM call WHERE event_id=e.id)"
_CALL_COLOUR: LiteralString = "(SELECT colour::text FROM call WHERE event_id=e.id)"


def _field(name: LiteralString) -> LiteralString:
    return f"coalesce(e.fields#>>'{{decoded,{name}}}',e.fields->>'{name}')"


_SLOT: LiteralString = f"coalesce({_CALL_SLOT},{_field('slot')})"
_FRAME: LiteralString = "coalesce(nullif(e.frame_type,''),'Unspecified')"
_META: dict[LiteralString, LiteralString] = {
    "slot": _SLOT,
    "network": f"""coalesce({_field("network")},{_field("system")},
        {_field("mcc")}||':'||{_field("mnc")},{_field("ran")},{_field("nac")})""",
    "site": f"coalesce({_field('site')},{_field('location_area')},{_field('site_code')})",
    "protection": f"""CASE WHEN e.encrypted OR 'true' IN ({_field("protected")},
        {_field("air_interface_encryption")},{_field("protected_voice")}) THEN 'true' ELSE 'false' END""",
    "opcode": f"coalesce({_field('opcode')},{_field('command')},{_field('function')})",
    "service": f"coalesce({_field('service')},{_field('service_class')},{_field('service_options')})",
    "colour": f"coalesce({_CALL_COLOUR},{_field('colour')},{_field('colour_code')})",
    "frame": _FRAME,
    "kind": "e.kind::text",
}
# Registration, status and position follow the identity reader. A grant is its own sort of frame.
_ACTIVITY: LiteralString = f"""CASE WHEN e.kind='frame' AND (e.frame_type='GTC' OR
    {_field("grant")} IS NOT NULL OR {_field("grants")} IS NOT NULL OR
    (e.frame_type='tsbk' AND {_field("manufacturer")}='0' AND {_field("opcode")} IN ('0','2','3','4')) OR
    concat_ws(' ',e.frame_type,{_field("service")},{_field("message")}) ~* '\\mgrant\\M')
    THEN 'grant' ELSE {WHAT} END"""
_PAIR: LiteralString = f"""SELECT min(x.party_id) FILTER (WHERE {_SEND}) AS sender,
    min(x.party_id) FILTER (WHERE {_RECEIVE}) AS recipient
    FROM event_party x JOIN party p ON p.id=x.party_id WHERE x.event_id=e.id AND {_WHO}
    HAVING count(DISTINCT x.party_id) FILTER (WHERE {_SEND})=1
       AND count(DISTINCT x.party_id) FILTER (WHERE {_RECEIVE})=1"""
_PARTIES: LiteralString = f"""(SELECT jsonb_agg(a ORDER BY role,scheme,value) FROM (
    SELECT p.scheme,p.value,x.role FROM event_party x JOIN party p ON p.id=x.party_id
    WHERE x.event_id=e.id AND {_WHO}) a)"""
_ID_FILTERS: dict[LiteralString, LiteralString] = {
    "group": _GROUP, "radio": _RADIO, "sender": _RADIO, "recipient": _WHO,
}  # fmt: skip
_VIEWS = ("overview", "channels", "groups", "pairs", "handsets", "frames", "timeline")


def _time(text: str) -> datetime:
    try:
        value = datetime.fromisoformat(text.replace(" ", "+"))
        if value.tzinfo is not None:
            return value.astimezone(UTC)
    except ValueError, OverflowError:
        pass
    raise Problem("bad_time", "Times must include a time zone.")


def _number(text: str, digits: int) -> int:
    if not (text.isascii() and text.isdigit() and len(text) <= digits):
        raise Problem("bad_number", "Use a whole number for frequency in hertz or page size.")
    return int(text)


def _scope(request: Request, *, frames: bool = False) -> tuple[LiteralString, dict[str, Any]]:
    asked = request.query_params
    controls = {"view", "after", "marker", "limit", "all"}
    names = {"system", "freq", "from", "to", *_META, *_ID_FILTERS}
    for name in asked:
        if name not in controls | names or len(asked.getlist(name)) > 1:
            raise Problem("bad_filter", "Choose only one value for each known filter.")
        if "\0" in asked[name] or len(asked[name]) > 500:
            raise Problem("bad_filter", "Use a shorter filter without control characters.")
    values: dict[str, Any] = {}
    conditions: list[LiteralString] = [
        "e.protocol_id IN (SELECT id FROM protocol WHERE name=ANY(%(protocols)s))",
        "e.kind='frame'" if frames else "e.kind IN ('frame','call','message')",
    ]
    system = asked.get("system")
    if system and system not in _SYSTEMS:
        raise Problem("bad_filter", "Choose a system from the list.")
    values["protocols"] = list(_SYSTEMS[system]) if system else list(_PROTOCOLS)
    for name, test in (("from", "e.t>=%(from)s"), ("to", "e.t<%(to)s")):
        if text := asked.get(name):
            values[name] = _time(text)
            conditions.append(test)
    if "from" in values and "to" in values and values["from"] >= values["to"]:
        raise Problem("bad_time", "From must be before the end of the time range.")
    if freq := asked.get("freq"):
        values["freq"] = _number(freq, 13)
        conditions.append("e.freq_hz=%(freq)s")
    for name, field in _META.items():
        if text := asked.get(name):
            values[name] = text
            conditions.append(f"({field})=%({name})s")
    pair: list[LiteralString] = []
    for name, schemes in _ID_FILTERS.items():
        if identity := asked.get(name):
            who = Identity.parse(identity)
            if who.network:
                raise Problem(
                    "no_network",
                    "Leave the network in the identity empty. Use Network to filter it.",
                )
            values[f"{name}_scheme"], values[f"{name}_value"] = who.scheme, who.value
            person = f"""SELECT p.id FROM party p WHERE p.scheme=%({name}_scheme)s
                AND p.value=%({name}_value)s AND {schemes}"""
            if name in ("sender", "recipient"):
                pair.append(f"pair.{name}=({person})")
            else:
                conditions.append(
                    f"EXISTS(SELECT FROM event_party x WHERE x.event_id=e.id AND x.party_id=({person}) OFFSET 0)"
                )
    if pair:
        directed = " AND ".join(pair)
        conditions.append(
            f"EXISTS(SELECT FROM ({_PAIR}) pair WHERE sender<>recipient AND {directed})"
        )
    return " AND ".join(conditions), values


@asynccontextmanager
async def _read(request: Request) -> AsyncGenerator[AsyncConnection]:
    async with _open(request) as conn:
        await conn.execute("SET LOCAL jit=off")
        yield conn


def _person(row: dict[str, Any]) -> dict[str, Any]:
    return {"id": str(Identity(row["scheme"], row["value"])), "value": row["value"]}


async def _window(
    conn: AsyncConnection,
    request: Request,
    where: LiteralString,
    values: dict[str, Any],
    limit: int,
) -> dict[str, Any]:
    """Use the search time and identity indexes before joining parties or decoding activity.

    A sparse search can run out of time before filling a page. Continue where the walk
    stopped, even if it found no matches. The marker freezes imports, not event times.
    """
    after = request.query_params.get("after")
    marker = request.query_params.get("marker")
    start = paging._open(after) if after else None
    if marker:
        number = paging._open(marker).marker
        if start and start.marker != number:
            raise Problem("bad_filter", "Continue from the same list.")
    elif start:
        number = start.marker
    else:
        [top] = await _rows(conn, "SELECT coalesce(max(id),0) AS id FROM event", {})
        number = top["id"]
    given = Filter(start=values.get("from"), end=values.get("to"), routine=True)
    match = Match(given, number, {**values, "marker": number})
    match.add(f"e.id<=%(marker)s AND ({where}) AND {hours.FROZEN}")
    # Every matching event must have this link. Prefer a handset to a potentially busy
    # group. The full predicate still checks roles, ambiguous directions and other filters.
    for key in ("radio", "sender", "recipient", "group"):
        if scheme := values.get(f"{key}_scheme"):
            value = values[f"{key}_value"]
            parties = await _rows(
                conn,
                "SELECT id FROM party WHERE scheme=%(scheme)s AND value=%(value)s",
                {"scheme": scheme, "value": value},
            )
            if parties:
                person = Person(parties[0]["id"], None, scheme, value, None)
                match.terms.append(Term(Who(id=person.id), [person]))
            else:
                match.nothing = True
            break
    place = Place(start.t, start.uid, start.recording) if start else None
    # Leave time in the first second for ranking or fetching item detail.
    found = await walk(conn, match, place, limit + 1, Clock(0.65))
    rows = found.rows[:limit]
    edge = rows[-1].place if len(found.rows) > limit else found.place
    if edge and edge == place:
        raise Problem("too_busy", "Could not search further. Choose a shorter time range.", 503)
    values["ids"] = [row.event for row in rows]
    return {
        "after": paging._seal(paging._Place(number, *edge)) if edge else None,
        "marker": paging._seal(paging._Place(number)),
        "searched_back_to": stamp(edge.t) if edge else None,
    }


# Index lookups only, even for a densely populated window. Do not let the planner turn a
# bounded list into a scan of every event when estimating the cost of the subsequent joins.
_SELECTED: LiteralString = """unnest(%(ids)s::bigint[]) ids(id) CROSS JOIN LATERAL
    (SELECT * FROM event WHERE id=ids.id OFFSET 0) e"""


async def items(request: Request) -> JSONResponse:
    """Page through frames or a timeline, keeping the list still across new loads."""
    frames = request.query_params.get("view", "frames")
    if frames not in ("frames", "timeline"):
        raise Problem("bad_filter", "Choose frames or a timeline.")
    where, values = _scope(request, frames=frames == "frames")
    size = _number(request.query_params.get("limit", "40"), 3)
    if not 1 <= size <= 100:
        raise Problem("bad_number", "A page can hold between 1 and 100 items.")
    async with _read(request) as conn:
        page = await _window(conn, request, where, values, size)
        rows = await _rows(
            conn,
            f"""SELECT e.event_key AS key,r.uid AS recording,e.t,
            (SELECT name FROM protocol WHERE id=e.protocol_id) AS protocol,
            e.kind::text AS kind,e.freq_hz,e.frame_type,e.encrypted,{_SLOT} AS slot,
            {_ACTIVITY} AS activity,{_PARTIES} AS people FROM {_SELECTED}
            JOIN recording r ON r.id=e.recording_id ORDER BY e.t DESC,e.uid DESC,r.uid DESC""",
            values,
        )
        people = []
        for row in rows:
            row["recording"] = row["recording"].hex
            roles = row.pop("people") or []
            row["system"] = _PROTOCOLS[row.pop("protocol")]
            for name, needed in (
                ("from", ("sender", "source")),
                ("to", ("receiver", "destination", "group")),
            ):
                found = {p["id"]: p for p in (_person(p) for p in roles if p["role"] in needed)}
                row[name] = [found[key] for key in sorted(found)]
                people.extend(row[name])
        await _name(conn, people)
        later = {"count": 0, "state": "exact"}
        if request.query_params.get("after") or request.query_params.get("marker"):
            later = await paging.arrivals(
                conn, page["marker"], where=f"({where}) AND {hours.ONE}", params=values
            )
    return JSONResponse({**page, "items": rows, "arrivals": later})


async def _rank(
    conn: AsyncConnection, scoped: LiteralString, values: dict[str, Any], view: str
) -> dict[str, Any]:
    count: LiteralString = "count(*) AS events,min(e.t) AS first,max(e.t) AS last"
    if view == "channels":
        rows = await _rows(
            conn,
            f"""{scoped}
            SELECT freq_hz,system,{count},count(*) FILTER (WHERE kind='frame') AS frames,
                count(*) FILTER (WHERE kind='call') AS calls,count(*) OVER () AS total
            FROM scoped e GROUP BY 1,2 ORDER BY events DESC,1,2 LIMIT %(most)s""",
            values,
        )
    elif view in ("groups", "handsets"):
        schemes = _GROUP if view == "groups" else _RADIO
        rows = await _rows(
            conn,
            f"""{scoped}
            SELECT p.scheme,p.value,{count},count(*) FILTER (WHERE kind='frame') AS frames,
                count(*) FILTER (WHERE kind='call') AS calls,count(*) FILTER (WHERE encrypted) AS encrypted,
                count(*) OVER () AS total FROM scoped e
            JOIN LATERAL (SELECT DISTINCT party_id FROM event_party WHERE event_id=e.id) x ON true
            JOIN party p ON p.id=x.party_id WHERE {schemes}
            GROUP BY 1,2 ORDER BY events DESC,1,2 LIMIT %(most)s""",
            values,
        )
        for row in rows:
            row["who"] = _person(row)
            del row["scheme"], row["value"]
        await _name(conn, [row["who"] for row in rows])
    else:  # pairs
        rows = await _rows(
            conn,
            f"""{scoped}, counted AS (
            SELECT sender,recipient,e.kind,{count} FROM scoped e
            JOIN LATERAL ({_PAIR}) pair ON sender<>recipient GROUP BY 1,2,3)
            SELECT a.scheme,a.value,b.scheme AS to_scheme,b.value AS to_value,
                events,kind::text,first,last,count(*) OVER () AS total
            FROM counted JOIN party a ON a.id=sender JOIN party b ON b.id=recipient
            ORDER BY events DESC,a.scheme,a.value,b.scheme,b.value,kind LIMIT %(most)s""",
            values,
        )
        for row in rows:
            row["from"] = _person(row)
            row["to"] = _person({"scheme": row.pop("to_scheme"), "value": row.pop("to_value")})
            del row["scheme"], row["value"]
        await _name(conn, [row[side] for row in rows for side in ("from", "to")])
    total = rows[0]["total"] if rows else 0
    for row in rows:
        del row["total"]
    return {"rows": rows, "total": total}


async def summary(request: Request) -> JSONResponse:
    """Count the chosen activity or rank its channels, identities and directed pairs."""
    asked = request.query_params
    view = asked.get("view", "overview")
    if view not in _VIEWS:
        raise Problem("bad_filter", "Choose a trunked radio view.")
    where, values = _scope(request, frames=view == "frames")
    values["most"] = 7 if view == "overview" else (None if asked.get("all") == "yes" else 40)
    values["systems"] = Jsonb(_PROTOCOLS)
    async with _read(request) as conn:
        page = await _window(conn, request, where, values, paging.COUNTED)
        scoped = f"""WITH scoped AS (SELECT e.id,e.t,e.freq_hz,e.kind,e.encrypted,
            %(systems)s::jsonb->>p.name AS system FROM {_SELECTED} JOIN protocol p ON p.id=e.protocol_id)"""
        found: dict[str, Any]
        if view in ("frames", "timeline"):
            label = _FRAME if view == "frames" else _ACTIVITY
            breakdown = await _rows(
                conn,
                f"""SELECT {label} AS label,count(*) AS events
                FROM {_SELECTED} GROUP BY 1 ORDER BY events DESC,1""",
                values,
            )
            found = {"breakdown": breakdown}
        elif view == "overview":
            [totals] = await _rows(
                conn,
                f"""{scoped} SELECT count(*) FILTER (WHERE kind='frame') AS frames,
                count(DISTINCT system) AS systems
                FROM scoped""",
                values,
            )
            found = totals
            for part in ("channels", "groups", "handsets"):
                found[part] = await _rank(conn, scoped, values, part)
        else:
            found = await _rank(conn, scoped, values, view)
    return JSONResponse(
        {
            **found,
            **page,
            "events": len(values["ids"]),
            "count_state": "at least" if page["after"] else "exact",
            "as_of": stamp(datetime.now(UTC)),
        }
    )


async def arrivals(request: Request) -> JSONResponse:
    """Check for matching items loaded after this list began, even at older times."""
    view = request.query_params.get("view", "frames")
    if view not in ("frames", "timeline"):
        raise Problem("bad_filter", "Choose frames or a timeline.")
    where, values = _scope(request, frames=view == "frames")
    async with _read(request) as conn:
        found = await paging.arrivals(
            conn,
            request.query_params.get("marker", ""),
            where=f"({where}) AND {hours.ONE}",
            params=values,
        )
    return JSONResponse(found)


routes = [
    Route("/trunked/items", items),
    Route("/trunked/summary", summary),
    Route("/trunked/arrivals", arrivals),
]
