"""The configured viewer over in-process HTTP, with an invented archive and no radio."""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from starlette.testclient import TestClient

from airsweeper import taxonomy
from airsweeper.config import ConfigError
from airsweeper.viewer import app
from airsweeper.viewer.query import Filter, search
from airsweeper.viewer.query.filter import Exactly
from tests.viewer.test_app import settings
from tests.viewer.test_auth_http import TOKEN, _start

_ENABLED = "[viewer.mcp]\nenabled = true"
_LOCAL = "http://localhost:8090"
_PEER = ("127.0.0.1", 50000)


def _rpc(method: str, **params: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


@pytest.fixture(autouse=True)
def archive(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = MagicMock(spec=app.Database)
    conn = pool.read.return_value.__aenter__.return_value
    conn.execute = AsyncMock()
    conn.execute.return_value.fetchone.return_value = (True,)
    pool.incompatible = False
    monkeypatch.setattr(app, "Database", lambda *_, **kw: pool)


@pytest.mark.parametrize("table", ["", "[viewer.mcp]\nenabled = false"])
def test_disabled(tmp_path: Path, table: str) -> None:
    with TestClient(app.create_app(settings(tmp_path, table)), _LOCAL, client=_PEER) as client:
        assert client.post("/mcp", json=_rpc("tools/list")).status_code == 404
        assert client.get("/mcp").status_code == 404


def test_requires_boolean(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"viewer.mcp.enabled"):
        settings(tmp_path, "[viewer.mcp]\nenabled = 'false'")


def test_read_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    safe = {"kind": "call", "encrypted": True, "freq_hz": 145012500}
    private = {"title": "example", "type": None, "id": 77, "path": "/private", "text": "secret"}

    async def page(_: Any, given: Filter, after: str | None, limit: int, *, sort: str) -> dict:
        assert sort == "newest"
        assert after is None
        if given == Filter() and limit == 20:
            return {"items": [private | safe]}
        if given == Filter(kinds=("call",), frequencies=(Exactly(145012500),)) and limit == 1:
            return {"items": [private | safe]}
        return {"items": []}

    monkeypatch.setattr(search, "page", page)
    viewer = app.create_app(settings(tmp_path, _ENABLED))
    with TestClient(viewer, _LOCAL, client=_PEER) as client:
        client.headers["accept"] = "application/json, text/event-stream"

        def result(method: str, **params: Any) -> dict:
            response = client.post("/mcp", json=_rpc(method, **params))
            assert response.status_code == 200
            return response.json()["result"]

        version = "2025-11-25"
        assert result("initialize", protocolVersion=version)["protocolVersion"] == version
        client.headers["mcp-protocol-version"] = version
        tools = result("tools/list")["tools"]
        assert "search_items" in {tool["name"] for tool in tools}
        assert all(tool["annotations"]["readOnlyHint"] for tool in tools)
        found = result(
            "tools/call",
            name="search_items",
            arguments={"kind": "call", "hz": 145012500, "limit": 1},
        )
        assert json.loads(found["content"][0]["text"]) == {"items": [safe]}
        recent = result("resources/read", uri="airsweeper://recent")
        assert json.loads(recent["contents"][0]["text"]) == {"items": [safe]}
        live = result("tools/call", name="get_live_status")
        assert json.loads(live["content"][0]["text"])["available"] is False
        assert client.post("/api/v1/items/resolve", json={}).status_code == 403
        assert "/mcp" not in client.get("/api/v1/openapi.json").json()["paths"]


def test_mcp_search_continuation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cursor = "example-page.12.0." + "a" * 32

    async def page(_: Any, given: Filter, after: str | None, limit: int, *, sort: str) -> dict:
        assert sort == "newest"
        assert given == Filter(kinds=("signal",)) and limit == 2
        if after is None:
            return {"items": [], "after": cursor}
        assert after == cursor
        return {"items": [{"kind": "signal", "title": "Example"}], "after": None}

    monkeypatch.setattr(search, "page", page)
    viewer = app.create_app(settings(tmp_path, _ENABLED))
    with TestClient(viewer, _LOCAL, client=_PEER) as client:
        client.headers["accept"] = "application/json, text/event-stream"

        def fetch(**kwargs: str) -> dict:
            arguments = {"kind": "signal", "limit": 2, **kwargs}
            body = _rpc("tools/call", name="search_items", arguments=arguments)
            reply = client.post("/mcp", json=body).json()["result"]
            return json.loads(reply["content"][0]["text"])

        first = fetch()
        assert first == {"items": [], "after": cursor}
        assert fetch(after=first["after"]) == {"items": [{"kind": "signal"}]}
        invalid = _rpc("tools/call", name="search_items", arguments={"after": "x" * 1024})
        assert client.post("/mcp", json=invalid).json()["error"]["code"] == -32602


def test_bundled_lookup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = {
        "invented": SimpleNamespace(label="Invented type", kind="signal"),
        "other": SimpleNamespace(label="Another type", kind="signal"),
    }
    monkeypatch.setattr(taxonomy, "load", lambda: data)
    with TestClient(app.create_app(settings(tmp_path, _ENABLED)), _LOCAL, client=_PEER) as client:
        call = _rpc("tools/call", name="list_detectors", arguments={"type": "invented"})
        result = client.post("/mcp", json=call).json()["result"]
        assert json.loads(result["content"][0]["text"]) == {
            "types": [{"type": "invented", "name": "Invented type", "category": "signal"}]
        }


def test_reader_browses_only_on_enabled_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    viewer = _start(tmp_path, monkeypatch, TOKEN + _ENABLED)
    with TestClient(viewer, _LOCAL, client=_PEER) as client:
        assert client.post("/mcp", json=_rpc("tools/list")).status_code == 401
        client.headers["Authorization"] = "Bearer " + "r" * 40
        assert client.post("/mcp", json=_rpc("tools/list")).status_code == 200
        call = _rpc("tools/call", name="list_detectors")
        result = client.post("/mcp", json=call).json()["result"]
        assert json.loads(result["content"][0]["text"])["types"]
        live = _rpc("tools/call", name="get_live_status")
        assert client.post("/mcp", json=live).json()["result"]["isError"] is True
        for path in ("/mcp/", "/api/v1/items/resolve"):
            refused = client.post(path, json={}, headers={"origin": _LOCAL})
            assert refused.status_code == 403
            assert refused.json()["error"]["code"] == "owner_required"


def test_mcp_requires_direct_opt_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    viewer = _start(tmp_path, monkeypatch, TOKEN)
    with TestClient(viewer, _LOCAL, client=_PEER) as client:
        assert client.post("/mcp", json=_rpc("tools/list")).status_code == 404


def test_live_service_is_not_contacted(tmp_path: Path) -> None:
    viewer = app.create_app(settings(tmp_path, "live = 'http://localhost:8091'\n" + _ENABLED))
    with TestClient(viewer, _LOCAL, client=_PEER) as client:
        call = _rpc("tools/call", name="get_live_status")
        assert client.post("/mcp", json=call).json()["result"]["isError"] is True


def test_live_limit_stays_on_the_live_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    viewer = _start(tmp_path, monkeypatch, "[viewer.rate_limits]\nlive = 1\n" + _ENABLED)
    with TestClient(viewer, _LOCAL, client=_PEER) as client:
        call = _rpc("tools/call", name="get_live_status")
        assert client.post("/mcp", json=call).json()["result"]["isError"] is True
        assert client.get("/api/v1/live").status_code == 200
        assert client.get("/api/v1/live").status_code == 429


def test_viewer_policy_cannot_grant_remote_access(tmp_path: Path) -> None:
    viewer = app.create_app(settings(tmp_path, _ENABLED), mcp_can_read=lambda _: False)
    with TestClient(viewer, _LOCAL, client=_PEER) as client:
        assert client.post("/mcp", json=_rpc("tools/list")).status_code == 403
    viewer = app.create_app(settings(tmp_path, _ENABLED), mcp_can_read=lambda _: True)
    with TestClient(viewer, _LOCAL, client=("192.0.2.1", 1234)) as client:
        assert client.post("/mcp", json=_rpc("tools/list")).status_code == 403
