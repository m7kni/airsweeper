"""Message rows: the Search list with a message preview and a separate payload state."""

from typing import Any

from psycopg import AsyncConnection
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper.viewer import content, paging
from airsweeper.viewer.api import pictures
from airsweeper.viewer.api.changes import tables
from airsweeper.viewer.api.items import _all, _Item, _texts
from airsweeper.viewer.api.search import _filter, _limit, _there
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.names import title
from airsweeper.viewer.query import Filter, search

_PREVIEW = 300
_DMR = ("dmr", "dmr-data")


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
        return ""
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
            {content.KEY_SOURCE} AS key_source,d.text,NULL AS mp3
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
            one, {"texts": [{"part": "message", "text": one["text"]}] if one["text"] else []}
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
        elif preview:
            text = next(_texts(item), {})
            visible = (text.get("text") or "").strip()
            row.update(
                text=visible[:_PREVIEW] or None,
                text_state="hidden" if text.get("hidden") else "available" if visible else "absent",
                payload_state="complete" if payload == "complete" else None,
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


routes = [Route("/messages", show), Route("/messages/pictures", report_pictures)]
