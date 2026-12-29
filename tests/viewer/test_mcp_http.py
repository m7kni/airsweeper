"""Drive a synthetic Starlette app in process, without sockets or viewer credentials."""

import json
from typing import Any

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from airsweeper.viewer.errors import Problem
from airsweeper.viewer.mcp_http import routes
from airsweeper.viewer.mcp_read import ReadTool, Row

_URL = "http://localhost:8020"
_VERSION = "2025-11-25"
_RECENT = "airsweeper://recent"
_PATH = "/invented/private/capture.sigmf-data"
_KEY, _REC = "a" * 64, "b" * 32
_HEADERS = {"accept": "application/json, text/event-stream"}
_TOOLS = {
    "search_items",
    "get_item",
    "get_conversation",
    "list_signals_at_frequency",
    "get_sweep_history",
    "list_identities",
    "get_live_status",
    "list_detectors",
}


def _request(method: str, id_: int = 1, **params: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": id_, "method": method, "params": params}


async def _unreachable(_: ReadTool, __: Row) -> Row:
    pytest.fail("a rejected request reached the viewer reader")


def test_streamable_round_trip() -> None:
    calls = []
    safe = {"key": _KEY, "recording": _REC, "encrypted": True, "freq_hz": 145_012_500}

    async def load(tool: ReadTool, arguments: Row) -> Row:
        calls.append((tool, dict(arguments)))
        return {
            "items": [safe | {"id": 761, "path": _PATH, "text": "invented protected words"}],
            "marker": 991,
        }

    app = Starlette(routes=routes(load, enabled=True))
    with TestClient(app, _URL, client=("127.0.0.1", 50000), headers=_HEADERS) as client:
        init = client.post(
            "/mcp",
            json=_request(
                "initialize",
                protocolVersion=_VERSION,
                capabilities={},
                clientInfo={"name": "synthetic", "version": "1"},
            ),
        )
        assert init.status_code == 200
        assert init.json()["result"]["protocolVersion"] == _VERSION
        assert init.json()["result"]["capabilities"] == {"tools": {}, "resources": {}}
        assert "mcp-session-id" not in init.headers
        client.headers["mcp-protocol-version"] = _VERSION
        ack = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert ack.status_code == 202 and not ack.content

        listed = client.post("/mcp", json=_request("tools/list", id_=2)).json()
        assert listed["id"] == 2
        tools = {row["name"]: row for row in listed["result"]["tools"]}
        assert tools.keys() == _TOOLS
        assert all(tool["annotations"]["readOnlyHint"] for tool in tools.values())
        assert tools["get_item"]["inputSchema"]["required"] == ["key", "recording"]

        response = client.post(
            "/mcp",
            json=_request("tools/call", id_=3, name="search_items", arguments={"kind": "call"}),
        )
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/json"
        assert response.headers["cache-control"] == "no-store"
        reply = response.json()
        assert reply["id"] == 3
        assert json.loads(reply["result"]["content"][0]["text"]) == {"items": [safe]}

        resources = client.post("/mcp", json=_request("resources/list")).json()
        assert [row["uri"] for row in resources["result"]["resources"]] == [_RECENT]
        recent = client.post("/mcp", json=_request("resources/read", uri=_RECENT)).json()
        [content] = recent["result"]["contents"]
        assert content["uri"] == _RECENT
        assert json.loads(content["text"]) == {"items": [safe]}
        assert calls == [("search_items", {"kind": "call"}), ("search_items", {"limit": 20})]

        assert client.get("/mcp").status_code == 405  # no standalone event stream
        assert client.delete("/mcp").status_code == 405  # no session to delete


def test_default_app_has_no_mcp_route() -> None:
    app = Starlette(routes=routes(_unreachable))
    with TestClient(app, _URL, client=("127.0.0.1", 50000)) as client:
        assert client.post("/mcp", json=_request("tools/list")).status_code == 404
        assert client.get("/mcp").status_code == 404


@pytest.mark.parametrize(
    ("peer", "headers", "allowed", "status"),
    [
        ("127.0.0.1", {"origin": _URL}, True, 200),
        ("::1", {"host": "[::1]:8020", "origin": "http://[::1]:8020"}, True, 200),
        ("192.0.2.1", {"x-forwarded-for": "127.0.0.1"}, True, 403),
        ("127.0.0.1", {"forwarded": "for=192.0.2.1"}, True, 403),
        ("127.0.0.1", {"host": "viewer.invalid"}, True, 403),
        ("127.0.0.1", {"origin": "http://viewer.invalid"}, True, 403),
        ("127.0.0.1", {"origin": "http://localhost:8021"}, True, 403),
        ("127.0.0.1", {"origin": "null"}, True, 403),
        ("127.0.0.1", {"origin": _URL}, False, 403),
    ],
)
def test_only_authorised_loopback_requests_reach_reads(
    peer: str, headers: dict[str, str], allowed: bool, status: int
) -> None:
    calls = []

    async def load(tool: ReadTool, _: Row) -> Row:
        calls.append(tool)
        return {"available": True}

    app = Starlette(routes=routes(load, enabled=True, can_read=lambda _: allowed))
    with TestClient(app, _URL, client=(peer, 50000), headers=headers) as client:
        reply = client.post("/mcp", json=_request("tools/call", name="get_live_status"))
        assert reply.status_code == status
        assert calls == (["get_live_status"] if status == 200 else [])


@pytest.mark.parametrize(
    ("method", "params", "code"),
    [
        ("tools/tune", {}, -32601),
        ("tools/call", {"name": "record"}, -32602),
        ("tools/call", {"name": "get_live_status", "arguments": {"url": _PATH}}, -32602),
        ("tools/call", {"name": "search_items", "arguments": {"q": "invented"}}, -32602),
        ("tools/call", {"name": "get_item", "arguments": {"key": 761}}, -32602),
        ("tools/call", {"name": "get_sweep_history", "arguments": {"hz": True}}, -32602),
        ("resources/read", {"uri": _PATH}, -32002),
    ],
)
def test_unsupported_reads_do_not_reach_loader(
    method: str, params: dict[str, Any], code: int
) -> None:
    app = Starlette(routes=routes(_unreachable, enabled=True))
    with TestClient(app, _URL, client=("127.0.0.1", 50000)) as client:
        reply = client.post("/mcp", json=_request(method, **params))
        assert reply.status_code == 200
        assert reply.json()["error"]["code"] == code
        assert _PATH not in reply.text


def test_transport_rejects_bad_input_without_starting_a_read() -> None:
    app = Starlette(routes=routes(_unreachable, enabled=True))
    with TestClient(app, _URL, client=("127.0.0.1", 50000)) as client:
        call = _request("tools/call", name="get_live_status")
        rejected = client.post("/mcp", json=call, headers={"mcp-protocol-version": "invented"})
        assert rejected.status_code == 400
        assert client.post("/mcp", json=[call]).status_code == 400
        assert client.post("/mcp", content=b"{").status_code == 415
        headers = {"content-type": "application/json"}
        assert client.post("/mcp", content=b"{", headers=headers).json()["error"]["code"] == -32700
        size = 2 * 1024 * 1024
        body = json.dumps(_request("ping")).encode().ljust(size)
        assert client.post("/mcp", content=body, headers=headers).status_code == 200
        assert client.post("/mcp", content=body + b" ", headers=headers).status_code == 413
        call.pop("id")
        notification = client.post("/mcp", json=call)
        assert notification.status_code == 202 and not notification.content


def test_loader_error_never_becomes_tool_text() -> None:
    async def broken(_: ReadTool, __: Row) -> Row:
        raise Problem("missing", f"Could not read {_PATH}", 503)

    app = Starlette(routes=routes(broken, enabled=True))
    with TestClient(app, _URL, client=("127.0.0.1", 50000)) as client:
        reply = client.post("/mcp", json=_request("tools/call", name="get_live_status"))
        assert reply.json()["result"]["isError"] is True
        assert _PATH not in reply.text
        recent = client.post("/mcp", json=_request("resources/read", uri=_RECENT))
        assert recent.json()["error"]["code"] == -32603
        assert _PATH not in recent.text
