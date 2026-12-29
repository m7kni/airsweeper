"""The read and projection boundary for viewer MCP, without a transport.

The caller supplies the viewer's authorisation decision for this read and a loader for the
corresponding existing read service. Only the projected reply may go on the wire. The search,
item and conversation services already compute ``encrypted`` using ``content.ENCRYPTED``.
Other services need not classify their rows: no projection carries content, even when clear.
"""

from __future__ import annotations

import math
import re
from collections.abc import Awaitable, Callable, Iterator, Mapping
from datetime import datetime
from enum import StrEnum
from typing import Any

from airsweeper import taxonomy
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.paging import stamp


class ReadTool(StrEnum):
    """Supported calls and the viewer read results their loader supplies."""

    SEARCH_ITEMS = "search_items"  # api.search.show
    GET_ITEM = "get_item"  # api.items.show
    GET_CONVERSATION = "get_conversation"  # api.calls.show
    LIST_SIGNALS_AT_FREQUENCY = "list_signals_at_frequency"  # api.sweep.events (exact Hz)
    GET_SWEEP_HISTORY = "get_sweep_history"  # api.sweep.history
    LIST_IDENTITIES = "list_identities"  # api.identities.show_list
    GET_LIVE_STATUS = "get_live_status"  # api.live.status
    LIST_DETECTORS = "list_detectors"  # api.catalogue.index (bundled types only)


type Row = Mapping[str, Any]
type Reply = dict[str, Any]
type Load = Callable[[ReadTool, Row], Awaitable[Row]]

RECENT_URI = "airsweeper://recent"
# Only carry bounded, opaque search continuations. The native query checks the filter.
CONTINUATION = r"^[a-zA-Z0-9_-]{1,384}\.[0-9]{1,12}\.[0-9]{1,12}\.[0-9a-f]{32}$"
_EVENT_NUMBERS = ("freq_hz", "bandwidth_hz", "seconds", "snr_db", "level_db")
_KINDS = frozenset({"call", "message", "frame", "signal"})
_CONFIDENCE = frozenset({"decoded", "measured", "likely", "unknown"})
_RADIO_STATES = frozenset({"planned", "recording", "listening", "opening", "fault", "free"})
_RECORDING_STATES = frozenset({"running", "saving", "complete", "partial", "failed"})


def _rows(reply: Row, name: str) -> Iterator[Row]:
    rows = reply.get(name)
    if isinstance(rows, list):
        yield from (row for row in rows if isinstance(row, dict))


def _numbers(row: Row, *names: str) -> Reply:
    return {
        name: value
        for name in names
        if type(value := row.get(name)) is int or (type(value) is float and math.isfinite(value))
    }


def _flags(row: Row, *names: str) -> Reply:
    return {name: row[name] for name in names if isinstance(row.get(name), bool)}


def _times(row: Row, *names: str) -> Reply:
    times = {}
    for name in names:
        value = row.get(name)
        if isinstance(value, str) and "T" in value:
            try:
                value = datetime.fromisoformat(value)
            except ValueError:
                continue
        if isinstance(value, datetime) and value.tzinfo is not None:
            try:
                times[name] = stamp(value)
            except OverflowError:  # an extreme timestamp with a non-UTC offset
                continue
    return times


def _choice(row: Row, name: str, choices: frozenset[str]) -> Reply:
    value = row.get(name)
    return {name: value} if isinstance(value, str) and value in choices else {}


def _keys(row: Row) -> Reply:
    """Only the viewer's public references, never a generic id, uid or row number."""
    return {
        name: value
        for name, size in (("key", 64), ("recording", 32))
        if isinstance(value := row.get(name), str) and re.fullmatch(f"[0-9a-f]{{{size}}}", value)
    }


def _type(row: Row) -> Reply:
    key = row.get("type")
    return {"type": key} if isinstance(key, str) and key in taxonomy.load() else {}


def _event(row: Row) -> Reply:
    # Do not copy text, raw bytes, matches, decoder fields, playback or identity information.
    return (
        _keys(row)
        | _times(row, "t")
        | _numbers(row, *_EVENT_NUMBERS)
        | _flags(row, "encrypted")
        | _choice(row, "kind", _KINDS)
        | _type(row)
    )


def _item(row: Row) -> Reply:
    if row.get("several") is True:
        return {"several": True, "items": [_event(item) for item in _rows(row, "items")]}
    # Details use named parts; keep only values of the same measurements as the search rows.
    heard = {
        name: part.get("value")
        for part in _rows(row, "heard")
        if isinstance(name := part.get("name"), str) and name in ("t", *_EVENT_NUMBERS)
    }
    # Item detail gives a display label at the top level, unlike a search row.
    key = next((p.get("value") for p in _rows(row, "source") if p.get("name") == "type"), None)
    return (
        _event(row)
        | _type({"type": key})
        | _times(heard, "t")
        | _numbers(heard, *_EVENT_NUMBERS)
        | _flags(row, "moved")
    )


def _sweep(row: Row) -> Reply:
    return (
        _times(row, "at", "first_t", "last_t")
        | _numbers(
            row, "hz", "width_hz", "level_db", "snr_db", "seconds", "duty", "heard", "covered"
        )
        | _choice(row, "confidence", _CONFIDENCE)
        | _type(row)
    )


def _live(row: Row, states: frozenset[str]) -> Reply:
    return (
        _times(row, "next_planned", "began", "ended")
        | _numbers(row, "hz", "centre_hz", "rate_hz", "seconds", "recorded_s", "dropped")
        | _choice(row, "state", states)
    )


def _detectors(row: Row) -> Iterator[Reply]:
    known = taxonomy.load()
    for entry in _rows(row, "entries"):
        key = entry.get("type")
        if isinstance(key, str) and key in known and entry.get("id") == f"type:{key}":
            signal = known[key]
            yield {"type": key, "name": signal.label, "category": signal.kind}


def _project(tool: ReadTool, row: Row) -> Reply:
    match tool:
        case ReadTool.SEARCH_ITEMS:
            result = {"items": [_event(item) for item in _rows(row, "items")]} | _flags(
                row, "complete"
            )
            after = row.get("after")
            if isinstance(after, str) and re.fullmatch(CONTINUATION, after):
                result["after"] = after
            return result
        case ReadTool.GET_ITEM:
            return _item(row)
        case ReadTool.GET_CONVERSATION:
            if row.get("several") is True:
                return {"several": True, "items": [_event(item) for item in _rows(row, "items")]}
            return (
                _event(row)
                | _times(row, "start", "end")
                | _numbers(row, "total", "copies", "earlier", "later")
                | {"calls": [_event(call) for call in _rows(row, "calls")]}
            )
        case ReadTool.LIST_SIGNALS_AT_FREQUENCY:
            return {"events": [_event(event) for event in _rows(row, "events")]} | _flags(
                row, "more"
            )
        case ReadTool.GET_SWEEP_HISTORY:
            signal = row.get("signal")
            return {
                "signal": _sweep(signal) if isinstance(signal, dict) else None,
                "visits": [_sweep(visit) for visit in _rows(row, "visits")],
            }
        case ReadTool.LIST_IDENTITIES:
            # Activity summaries, not station names, raw identity values or reusable identifiers.
            return {
                "identities": [
                    _numbers(one, "events") | _times(one, "first", "last")
                    for one in _rows(row, "identities")
                ]
            } | _flags(row, "more")
        case ReadTool.GET_LIVE_STATUS:
            return (
                _flags(row, "available")
                | _times(row, "checked")
                | {
                    "radios": [_live(radio, _RADIO_STATES) for radio in _rows(row, "radios")],
                    "recordings": [
                        _live(recording, _RECORDING_STATES)
                        for recording in _rows(row, "recordings")
                    ],
                }
            )
        case ReadTool.LIST_DETECTORS:
            return {"types": list(_detectors(row))}


def _require(can_read: bool) -> None:
    if can_read is not True:
        raise Problem("read_refused", "Reading is not allowed on this viewer.", 403)


async def _read(tool: ReadTool, arguments: Row, load: Load) -> Reply:
    try:
        row = await load(tool, arguments)
    except Problem as error:
        # Native messages can contain input, storage details or a service's fault message.
        raise Problem(
            "read_failed",
            "The viewer could not complete this read.",
            error.status,
            retry=error.body["error"]["retry"] is True,
        ) from None
    return _project(tool, row)


async def read_tool(name: str, arguments: Row, load: Load, *, can_read: bool) -> Reply:
    """Dispatch an authorised read to its loader and return only MCP-safe data."""
    _require(can_read)
    try:
        tool = ReadTool(name)
    except ValueError:
        raise Problem("no_tool", "There is no such read tool.", 404) from None
    return await _read(tool, arguments, load)


async def read_resource(uri: str, load: Load, *, can_read: bool) -> Reply:
    """Read the first page of the native newest-first search using the same policy as tools."""
    _require(can_read)
    if uri != RECENT_URI:
        raise Problem("no_resource", "There is no such read resource.", 404)
    return await _read(ReadTool.SEARCH_ITEMS, {"limit": 20}, load)
