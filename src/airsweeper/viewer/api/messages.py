"""Message rows: the Search list with a message preview and a separate payload state."""

from datetime import timedelta
from typing import Any

from psycopg import AsyncConnection
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer import content, ids, paging, refresh
from airsweeper.viewer.api import items as item_api
from airsweeper.viewer.api import pictures
from airsweeper.viewer.api.changes import tables
from airsweeper.viewer.api.items import _all, _Item, _texts, protocol_summary
from airsweeper.viewer.api.search import _filter, _limit, _there
from airsweeper.viewer.api.summary import _name, _public
from airsweeper.viewer.edits.store import copy_there
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.names import title
from airsweeper.viewer.paging import stamp
from airsweeper.viewer.query import Filter, search

_PREVIEW = 300
_DMR = ("dmr", "dmr-data")
_THREAD_TEXT = 2000
_THREAD_LIMIT = 100
_THREAD_MOST = 200
_THREAD_WINDOW = 24 * 60 * 60
_THREAD_WINDOW_MOST = 7 * 24 * 60 * 60
_THREAD_SENDERS = frozenset(("sender", "source", "device"))
_THREAD_GROUP = frozenset(("group", "talkgroup", "channel", "address", "address-0"))
_THREAD_DIRECT = frozenset(("receiver", "destination", "recipient"))
_THREAD_TARGETS = _THREAD_GROUP | _THREAD_DIRECT
_THREAD_META = (
    "type", "function", "speed", "address", "hop_limit", "channel", "blocks", "blocks_received",
    "payload_state", "destination", "source", "pdu_type", "service", "zone", "paging_area",
    "port", "path", "slot", "udt_format", "packet_format", "certainty", "corrected_bits",
    "network_version", "frame", "services", "country_code", "operator_code", "subsequence",
)  # fmt: skip


def _report(item: _Item, protocol: str) -> str:
    """Summarise recognised metadata with the item panel's visibility rules."""
    sonde = protocol in ("rs41", "dfm", "m10", "m20")
    if protocol == "aprs":
        fields = {"type": "Report"}
    elif protocol == "acars":
        fields = {"label": "Label", "mode": "Mode", "block_id": "Block"}
    elif protocol in ("vdl2", "vdl-2"):
        fields = {"type": "Frame"}
    elif protocol in ("lora", "lorawan", "meshcore", "meshtastic"):
        fields = {
            "type": "Packet",
            "factor": "Spreading factor",
            "symbol_rate": "Baud",
            "hop_limit": "Hop limit",
        }
    elif protocol in ("lrpt", "hrpt"):
        fields = {"width": "Width", "height": "Height", "frames_in_run": "Frames"}
    elif protocol == "sat-telemetry":
        fields = {"octets": "Octets"}
    elif protocol == "orbcomm":
        fields = {"channel_hz": "Channel (Hz)", "list_index": "List index"}
    elif protocol == "inmarsat-c":
        fields = {
            "network_version": "Network version",
            "frame": "Frame",
            "signalling_channels": "Signalling channels",
            "services": "Services",
        }
    elif sonde:
        fields = {"type": "Sonde"}
    else:
        summary = protocol_summary(item, protocol, include_readings=True)
        return " · ".join(f"{one['label']}: {one['value']}" for one in summary[:4])
    parts = []
    for key, label in fields.items():
        value = item.value(key)
        if type(value) in (str, int, float) and not item.hidden((key,), value):
            parts.append(f"{label}: {str(value)[:48]}")
    if sonde:
        # listen_sondes.records keeps the original fields together. Never display the object.
        telemetry = item.value("telemetry")
        if isinstance(telemetry, dict):
            for key, label in (("frame", "Frame"), ("temp", "Temperature (C)")):
                value = telemetry.get(key)
                if type(value) in (int, float) and not item.hidden(("telemetry", key), value):
                    parts.append(f"{label}: {str(value)[:48]}")
    return " · ".join(parts)


async def _previews(conn: AsyncConnection, rows: list[dict[str, Any]], group: str) -> None:
    """Add only the parts this list shows, using the item panel's disclosure policy for text."""
    for row in rows:
        row["title"] = row["title"] or title(row["type"])
        row["text"] = None  # the Search snippet is not the item panel's content decision
    if not rows:
        return
    preview = group not in ("batches", "reports")
    values = {
        "keys": [r["key"] for r in rows], "recordings": [r["recording"] for r in rows],
        "preview": preview,
    }  # fmt: skip
    found = await _all(
        conn,
        f"""SELECT e.event_key AS key,r.uid AS recording,r.path,e.kind::text AS kind,
            e.fields,coalesce({content.MARKED},false) AS encrypted,
            {content.PROTECTION} AS protection,{content.HEADER_ONLY} AS header_only,
            {content.KEY_SOURCE} AS key_source,d.text,NULL AS mp3,
            coalesce((SELECT json_agg(json_build_object('name',m.name,'value',m.value,'unit',m.unit)
                ORDER BY m.name) FROM measurement m WHERE m.event_id=e.id),'[]'::json) AS measurements
        FROM unnest(%(keys)s::text[],%(recordings)s::uuid[]) w(key,recording)
        JOIN recording r ON r.uid=w.recording
        -- Keep the lookup per page key rather than scanning every frame for a hash join.
        CROSS JOIN LATERAL (SELECT * FROM event WHERE recording_id=r.id
            AND uid=left(w.key,32)::uuid AND event_key=w.key OFFSET 0) e
        LEFT JOIN document d ON %(preview)s AND d.event_id=e.id AND d.part='message'""",
        values,
    )
    details = {(one["key"], one["recording"].hex): one for one in found}
    for row in rows:
        one = details[(row["key"], row["recording"])]
        item = _Item(
            one,
            {
                "texts": [{"part": "message", "text": one["text"]}] if one["text"] else [],
                "readings": one.get("measurements") or [],
            },
        )
        payload = item.value("payload_state") if row["type"] in _DMR else None
        protection = one.get("protection") or content.protection(
            one.get("fields"), one["encrypted"]
        )
        header_only = one.get("header_only")
        if header_only is None:
            header_only = content.header_only(one.get("fields"), one["encrypted"])
        key_source = one.get("key_source") or content.key_source(one.get("fields"))
        row["protection"] = protection
        row["header_only"] = header_only
        if key_source is not None:
            row["key_source"] = key_source
        else:
            row.pop("key_source", None)
        if one["encrypted"] or payload == "encrypted":
            # The list calls the safe time and type title "t" and "title".
            row.update(
                content.without(row), t=row["t"], title=row["title"], encrypted=True,
                protection="encrypted",
                header_only=header_only or content.header_only(one.get("fields"), True),
                text_state="hidden", payload_state="encrypted",
            )  # fmt: skip
            if key_source is not None:
                row["key_source"] = key_source
            else:
                row.pop("key_source", None)
        elif payload == "incomplete":
            row.update(text_state="absent", payload_state=payload)
        elif group == "reports":
            if report := _report(item, row["type"]):
                row["report"] = report
            if summary := protocol_summary(item, row["type"], include_readings=True):
                row["summary"] = summary
        elif preview:
            text = next(_texts(item), {})
            visible = (text.get("text") or "").strip()
            row.update(
                text=visible[:_PREVIEW] or None,
                text_state="hidden" if text.get("hidden") else "available" if visible else "absent",
                payload_state="complete" if payload == "complete" else None,
            )
            if summary := protocol_summary(item, row["type"], include_readings=True):
                row["summary"] = summary


def _thread_number(request: Request, name: str, default: int, most: int) -> int:
    text = request.query_params.get(name, str(default))
    if not (text.isascii() and text.isdigit() and len(text) < 10 and int(text)):
        raise Problem("bad_number", f"{name} must be a whole number above 0.")
    return min(int(text), most)


async def _thread_parties(conn: AsyncConnection, event_id: int) -> list[dict[str, Any]]:
    return await _all(
        conn,
        """SELECT x.role,q.scheme,q.value,q.id AS party_id FROM event_party x
        JOIN party q ON q.id=x.party_id WHERE x.event_id=%(id)s
        ORDER BY x.role NOT IN ('sender','source'),x.role,q.scheme,q.value""",
        {"id": event_id},
    )


async def _thread_rows(
    conn: AsyncConnection, seed: dict[str, Any], limit: int, window: timedelta
) -> list[dict[str, Any]]:
    parties = await _thread_parties(conn, seed["id"])
    senders = [p for p in parties if p["role"] in _THREAD_SENDERS]
    targets = [p for p in parties if p["role"] in _THREAD_TARGETS]
    group_targets = [p for p in targets if p["role"] in _THREAD_GROUP]
    all_ids = sorted({p["party_id"] for p in parties})
    values: dict[str, Any] = {
        "protocol": seed["protocol"],
        "start": seed["t"] - window,
        "end": seed["t"] + window,
        "seed_t": seed["t"],
        "seed_id": seed["id"],
    }
    if group_targets:
        by = "recipient"
        values["ids"] = sorted({p["party_id"] for p in group_targets})
        values["roles"] = sorted(_THREAD_GROUP)
        match = """EXISTS(SELECT FROM event_party x WHERE x.event_id=e.id
            AND x.party_id = ANY(%(ids)s) AND x.role = ANY(%(roles)s))"""
    elif senders and targets:
        by = "party"
        values["sender_ids"] = sorted({p["party_id"] for p in senders})
        values["target_ids"] = sorted({p["party_id"] for p in targets})
        values["sender_roles"] = sorted(_THREAD_SENDERS)
        values["target_roles"] = sorted(_THREAD_DIRECT)
        match = """((EXISTS(SELECT FROM event_party x WHERE x.event_id=e.id
                AND x.party_id = ANY(%(sender_ids)s) AND x.role = ANY(%(sender_roles)s))
            AND EXISTS(SELECT FROM event_party x WHERE x.event_id=e.id
                AND x.party_id = ANY(%(target_ids)s) AND x.role = ANY(%(target_roles)s)))
        OR (EXISTS(SELECT FROM event_party x WHERE x.event_id=e.id
                AND x.party_id = ANY(%(target_ids)s) AND x.role = ANY(%(sender_roles)s))
            AND EXISTS(SELECT FROM event_party x WHERE x.event_id=e.id
                AND x.party_id = ANY(%(sender_ids)s) AND x.role = ANY(%(target_roles)s))))"""
    elif targets:
        by = "recipient"
        values["ids"] = sorted({p["party_id"] for p in targets})
        values["roles"] = sorted({p["role"] for p in targets})
        match = """EXISTS(SELECT FROM event_party x WHERE x.event_id=e.id
            AND x.party_id = ANY(%(ids)s) AND x.role = ANY(%(roles)s))"""
    elif all_ids:
        by = "party"
        values["ids"] = all_ids
        values["roles"] = sorted({p["role"] for p in parties})
        match = """EXISTS(SELECT FROM event_party x WHERE x.event_id=e.id
            AND x.party_id = ANY(%(ids)s) AND x.role = ANY(%(roles)s))"""
    else:
        by = "channel"
        match = "e.freq_hz IS NOT DISTINCT FROM %(freq)s"
        values["freq"] = seed["freq_hz"]
    text_condition = f"""(EXISTS(SELECT FROM document d WHERE d.event_id=e.id
        AND d.part='message' AND btrim(d.text)<>'') OR {content.MARKED})"""
    source = f"""FROM event e JOIN recording r ON r.id=e.recording_id
        JOIN protocol p ON p.id=e.protocol_id
        WHERE p.name IS NOT DISTINCT FROM %(protocol)s AND e.kind IN ('message','frame')
            AND e.t>=%(start)s AND e.t<=%(end)s AND {text_condition} AND {match}"""
    before = max(1, (limit + 1) // 2)
    after = max(0, limit - before)
    values |= {"before": before, "after": after}
    picked = await _all(
        conn,
        f"""SELECT id FROM (
            (SELECT e.id {source} AND e.t<=%(seed_t)s
                ORDER BY (e.id=%(seed_id)s) DESC,e.t DESC,e.id DESC LIMIT %(before)s)
            UNION ALL
            (SELECT e.id {source} AND e.t>%(seed_t)s
                ORDER BY e.t ASC,e.id ASC LIMIT %(after)s)
        ) picked""",
        values,
    )
    if not picked:
        return []
    rows = await _all(
        conn,
        f"""SELECT e.id,e.event_key AS key,r.uid AS recording,e.t,e.kind::text AS kind,
            p.name AS protocol,e.fields,e.checked::text AS checked,
            coalesce({content.MARKED},false) AS encrypted,
            r.path,c.mp3,
            (SELECT d.text FROM document d WHERE d.event_id=e.id AND d.part='message' LIMIT 1) AS text,
            (SELECT jsonb_agg(jsonb_build_object('role',x.role,'scheme',q.scheme,'value',q.value,
                    'party_id',q.id) ORDER BY x.role NOT IN ('sender','source'),x.role,q.scheme,q.value)
                FROM event_party x JOIN party q ON q.id=x.party_id WHERE x.event_id=e.id) AS parties
            FROM event e JOIN recording r ON r.id=e.recording_id
            JOIN protocol p ON p.id=e.protocol_id LEFT JOIN call c ON c.event_id=e.id
            WHERE e.id = ANY(%(ids)s) ORDER BY e.t,e.id""",
        {"ids": [one["id"] for one in picked]},
    )
    return [row | {"by": by} for row in rows]


async def thread(request: Request) -> JSONResponse:
    """Show the bounded text thread around one message or frame, in time order.

    Give "recording" if the key is in two. "limit" bounds the number of items and "window" the
    seconds each side of this one. Withheld encrypted payloads stay redacted.
    """
    key = ids.item(request.path_params["key"])
    limit = _thread_number(request, "limit", _THREAD_LIMIT, _THREAD_MOST)
    seconds = _thread_number(request, "window", _THREAD_WINDOW, _THREAD_WINDOW_MOST)
    window = timedelta(seconds=seconds)
    async with tables(request.app.state.db.read()) as conn:
        if not await copy_there(conn):
            raise Problem("no_copy", "The search copy is not there now.", 503, retry=True)
        places, _ = await item_api.place(conn, key, request.query_params.get("recording", ""))
        if len(places) > 1:
            return JSONResponse({"several": True, "items": await item_api._choice(conn, places)})
        [(key, recording)] = places
        rows = await _all(
            conn,
            f"""SELECT e.id,e.event_key AS key,r.uid AS recording,e.t,e.kind::text AS kind,
                p.name AS protocol,e.freq_hz,e.fields,coalesce({content.MARKED},false) AS encrypted,
                EXISTS(SELECT FROM document d WHERE d.event_id=e.id AND d.part='message'
                    AND btrim(d.text)<>'') AS has_text
                FROM event e JOIN recording r ON r.id=e.recording_id
                LEFT JOIN protocol p ON p.id=e.protocol_id
                WHERE e.uid=left(%(key)s,32)::uuid AND e.event_key=%(key)s
                    AND r.uid=%(recording)s""",
            {"key": key, "recording": recording},
        )
        if not rows:
            raise Problem("no_item", "This item is not in the search copy any more.", 404)
        seed = rows[0]
        if seed["kind"] not in ("message", "frame") or not (seed["has_text"] or seed["encrypted"]):
            return JSONResponse({"several": False, "thread": None, "items": []})
        found = await _thread_rows(conn, seed, limit, window)
        named = bool(await refresh.existing(conn, "viewer.name"))
        items = []
        for row in found:
            parties = row["parties"] or []
            identities = []
            for one in parties:
                who = _public({"scheme": one["scheme"], "value": one["value"]})
                who["role"] = one["role"]
                identities.append(who)
            if named and identities:
                await _name(conn, identities)
            item = _Item(
                row, {"texts": [{"part": "message", "text": row["text"]}] if row["text"] else []}
            )
            text, state = None, "absent"
            if row["encrypted"]:
                state = "hidden"
            elif row["text"] and row["text"].strip():
                part = next(_texts(item), None)
                if part and part.get("text"):
                    text, state = part["text"][:_THREAD_TEXT], "available"
                elif part and part.get("hidden"):
                    state = "hidden"
            payload = None
            if row["protocol"] in _DMR:
                payload = item.value("payload_state")
                if row["encrypted"] or payload == "encrypted":
                    payload = "encrypted"
                elif payload not in ("complete", "incomplete"):
                    payload = None
            meta: dict[str, Any] = {}
            for name in _THREAD_META:
                value = item.value(name)
                if value is None or item.hidden((name,), value) is not None:
                    continue
                if isinstance(value, list):
                    if not all(isinstance(one, str) and len(one) <= 128 for one in value[:16]):
                        continue
                    value = value[:16]
                elif isinstance(value, str):
                    value = value[:200]
                elif not isinstance(value, bool | int | float):
                    continue
                meta[name] = value
            items.append(
                {
                    "key": row["key"],
                    "recording": row["recording"].hex,
                    "t": stamp(row["t"]),
                    "kind": row["kind"],
                    "type": row["protocol"],
                    "title": title(row["protocol"]),
                    "encrypted": row["encrypted"],
                    "checked": row["checked"],
                    "text": text,
                    "text_state": state,
                    "payload_state": payload,
                    "identities": identities,
                    "meta": meta,
                    "current": row["key"] == seed["key"] and row["recording"] == seed["recording"],
                }
            )
    return JSONResponse(
        {
            "several": False,
            "thread": {
                "type": seed["protocol"],
                "title": title(seed["protocol"]),
                "by": found[0]["by"] if found else "channel",
                "window_seconds": seconds,
                "limit": limit,
            },
            "current": {"key": seed["key"], "recording": seed["recording"].hex},
            "items": items,
        }
    )


async def show(request: Request) -> JSONResponse:
    """List previews, pages, batch checks or protocol reports with the Search filter and cursor.

    Keep the sort unchanged when continuing. Use the returned filter and marker with
    /search/count. Payload state describes what the handset reader assembled, separately
    from the event's check (which can be for a header).
    """
    given, read = _filter(request.query_params)
    group = given.message_group or "messages"
    if given.message_group is None:
        given = given.join(Filter(message_group=group))
    limit = _limit(request)
    async with tables(request.app.state.db.read()) as conn:
        await _there(conn)
        found = await search.page(
            conn,
            given,
            request.query_params.get("after"),
            limit,
            sort=request.query_params.get("sort", "newest"),
        )
        await _previews(conn, found["items"], group)
    return JSONResponse(
        {
            "read": read,
            "filter": given.json(),
            "titles": {v: title(v) for v in given.types},
            **found,
        }
    )


async def report_pictures(request: Request) -> JSONResponse:
    """Read the gallery for a checked and clear report filter and its optional page marker."""
    given, _ = _filter(request.query_params)
    if given.message_group != "reports" or not given.checked_clear:
        raise Problem("bad_filter", "Choose checked and clear protocol reports for this gallery.")
    after_load = request.query_params.get("marker")
    marker = paging._open(after_load).marker if after_load is not None else None
    async with tables(request.app.state.db.read()) as conn:
        await _there(conn)
        items = await pictures.for_reports(conn, given, marker)
    return JSONResponse({"items": items})


routes = [
    Route("/messages", show),
    Route("/messages/pictures", report_pictures),
    Route("/items/{key}/thread", thread),
]
