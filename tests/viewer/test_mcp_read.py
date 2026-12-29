"""Use invented viewer replies, including fields a careless reader might pass through."""

import asyncio
from copy import deepcopy

import pytest

from airsweeper import taxonomy
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.mcp_read import ReadTool, Row, read_resource, read_tool

_KEY, _REC = "a" * 64, "b" * 32
_PATH = "/invented/private/capture.sigmf-data"
_T = "2026-01-01T00:00:00.000000Z"
_HZ = 145_012_500
_PRIVATE = {
    "id": 3911,
    "event_id": 3912,
    "path": _PATH,
    "raw": "invented protected bytes",
    "text": "invented protected words",
    "fields": {"decoded": {"protected": True, "body": "invented protected body"}},
    "transcript": {"text": "invented protected speech", "segments": [{"file": _PATH}]},
    "identities": [{"scheme": "invented-radio", "value": "invented-sender", "id": 3913}],
    "receiver": "invented-receiver",
    "radio": "invented-radio",
    "title": _PATH,
    "name": _PATH,
    "reason": _PATH,
    "mp3": "capture.mp3",
    "parts": ["capture.sigmf-data"],
    "note": "capture.txt",
}
_ITEM = {"key": _KEY, "recording": _REC, "kind": "call", "encrypted": True}
_HEARD = {"t": _T, "freq_hz": _HZ}
_EVENT = _ITEM | _HEARD


@pytest.mark.parametrize(
    ("name", "native", "safe"),
    [
        (
            "get_item",
            _PRIVATE | {"type": "Invented type", "source": [{"name": "type", "value": "invented"}]},
            {"type": "invented"},
        ),
        (
            "search_items",
            {
                "items": [
                    _PRIVATE | _EVENT | {"matched": [{"asked": _PATH}]},
                    _PRIVATE | _EVENT | {"encrypted": False, "key": 3911, "recording": 3912},
                ],
                "complete": True,
                "marker": 3914,
                "after": _PATH,
            },
            {
                "items": [_EVENT, _HEARD | {"kind": "call", "encrypted": False}],
                "complete": True,
            },
        ),
        (
            "get_item",
            _PRIVATE
            | _ITEM
            | {
                "heard": [
                    {"name": "t", "value": _T, "find": _PATH},
                    {"name": "freq_hz", "value": _HZ, "label": _PATH},
                    {"name": "snr_db", "value": {"id": 3915, "value": _PATH}},
                ],
                "setup": [{"name": "file", "value": _PATH}],
            },
            _EVENT,
        ),
        (
            "get_conversation",
            _PRIVATE
            | _ITEM
            | {"calls": [_PRIVATE | _EVENT | {"speaker": {"id": 3916}, "status": "encrypted"}]},
            _ITEM | {"calls": [_EVENT]},
        ),
        (
            "list_signals_at_frequency",
            {"events": [_PRIVATE | {"t": _T, "kind": "frame", "type": _PATH}], "more": False},
            {"events": [{"t": _T, "kind": "frame"}], "more": False},
        ),
        (
            "get_sweep_history",
            {
                "signal": _PRIVATE | {"hz": _HZ, "confidence": "measured", "key": _KEY},
                "visits": [_PRIVATE | {"at": _T, "hz": _HZ, "level_db": -18.5, "gain": _PATH}],
                "neighbours": [_PRIVATE],
            },
            {
                "signal": {"hz": _HZ, "confidence": "measured"},
                "visits": [{"at": _T, "hz": _HZ, "level_db": -18.5}],
            },
        ),
        (
            "list_identities",
            {
                "identities": [
                    _PRIVATE | {"scheme": "invented-radio", "value": "RX-EX", "events": 3}
                ],
                "more": False,
            },
            {"identities": [{"events": 3}], "more": False},
        ),
        (
            "get_live_status",
            _PRIVATE
            | {
                "available": True,
                "radios": [_PRIVATE | {"state": "free", "hz": _HZ, "warning": {"message": _PATH}}],
                "recordings": [_PRIVATE | {"state": "complete", "recorded_s": 4.0}],
            },
            {
                "available": True,
                "radios": [{"state": "free", "hz": _HZ}],
                "recordings": [{"state": "complete", "recorded_s": 4.0}],
            },
        ),
        (
            "list_detectors",
            {
                "entries": [
                    _PRIVATE | {"id": "type:invented", "type": "invented", "description": _PATH},
                    _PRIVATE | {"id": "type:other", "type": "other", "description": _PATH},
                ],
                "writable": True,
            },
            {"types": [{"type": "invented", "name": "Invented type", "category": "signal"}]},
        ),
    ],
)
def test_each_read_returns_only_safe_metadata(
    name: str, native: Row, safe: Row, monkeypatch: pytest.MonkeyPatch
) -> None:
    signal = taxonomy.SignalType("invented", "Invented type", "test", "signal", "An example.")
    monkeypatch.setattr(taxonomy, "load", lambda: taxonomy.Taxonomy({signal.id: signal}, {}))
    before = deepcopy(native)

    async def load(tool: ReadTool, _: Row) -> Row:
        assert tool == name
        return native

    assert asyncio.run(read_tool(name, {}, load, can_read=True)) == safe
    assert native == before


@pytest.mark.parametrize("name", ["get_item", "get_conversation"])
def test_ambiguous_references_only_show_public_keys(name: str) -> None:
    async def load(_: ReadTool, __: Row) -> Row:
        return {
            "several": True,
            "items": [_PRIVATE | {"key": _KEY, "recording": _REC, "t": _T}, {"key": _PATH}],
        }

    assert asyncio.run(read_tool(name, {}, load, can_read=True)) == {
        "several": True,
        "items": [{"key": _KEY, "recording": _REC, "t": _T}, {}],
    }


def test_recent_is_a_bounded_search_with_the_same_projection() -> None:
    async def load(tool: ReadTool, arguments: Row) -> Row:
        assert tool == "search_items"
        assert 0 < arguments["limit"] <= 20
        assert not arguments.keys() - {"limit"}
        return {"items": [_PRIVATE | _EVENT]}

    assert asyncio.run(read_resource("airsweeper://recent", load, can_read=True)) == {
        "items": [_EVENT]
    }


def test_denied_reads_and_mutations_never_reach_the_loader() -> None:
    async def unreachable(_: ReadTool, __: Row) -> Row:
        pytest.fail("a refused request reached the viewer reader")

    for name in ReadTool:
        with pytest.raises(Problem) as denied:
            asyncio.run(read_tool(name, {}, unreachable, can_read=False))
        assert denied.value.status == 403
    with pytest.raises(Problem) as denied:
        asyncio.run(read_resource("airsweeper://recent", unreachable, can_read=False))
    assert denied.value.status == 403
    with pytest.raises(Problem) as unknown:
        asyncio.run(read_resource("airsweeper://record", unreachable, can_read=True))
    assert unknown.value.status == 404
    for name in ("tune", "record", "search/freeze", "save_note", _PATH):
        with pytest.raises(Problem) as missing:
            asyncio.run(read_tool(name, {}, unreachable, can_read=True))
        assert missing.value.status == 404
        assert name not in str(missing.value)


def test_native_errors_keep_retry_without_the_original_message() -> None:
    async def load(_: ReadTool, __: Row) -> Row:
        raise Problem("not_here", f"Could not open {_PATH}", 503, retry=True)

    with pytest.raises(Problem) as failed:
        asyncio.run(read_tool("get_sweep_history", {}, load, can_read=True))
    assert failed.value.status == 503
    assert failed.value.body["error"]["retry"] is True
    assert _PATH not in str(failed.value.body)
