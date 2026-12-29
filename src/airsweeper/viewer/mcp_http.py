"""Opt-in, stateless Streamable HTTP for the viewer's read-only MCP calls."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from ipaddress import ip_address
from typing import Any

from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response
from starlette.routing import Route

from airsweeper import __version__
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.mcp_read import (
    CONTINUATION,
    RECENT_URI,
    Load,
    ReadTool,
    read_resource,
    read_tool,
)
from airsweeper.web.app import authority

_VERSION = "2025-11-25"
_VERSIONS = {_VERSION, "2025-06-18", "2025-03-26"}
_MAX_BODY = 2 * 1024 * 1024
_HEADERS = {"cache-control": "no-store", "x-content-type-options": "nosniff"}
_RECENT = {"uri": RECENT_URI, "name": "Recent items", "mimeType": "application/json"}
_ITEM = {
    "key": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
    "recording": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
}
_HZ = {"type": "integer", "minimum": 1, "maximum": 999_999_999_999_999}
_TYPE = {"type": "string", "pattern": "^[a-z0-9][a-z0-9_-]{0,79}$"}


@dataclass(frozen=True, slots=True)
class _Tool:
    description: str
    properties: dict[str, dict[str, Any]] = field(default_factory=dict)
    required: tuple[str, ...] = ()

    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": self.properties,
            "required": list(self.required),
            "additionalProperties": False,
        }

    def accepts(self, arguments: Any) -> bool:
        if (
            not isinstance(arguments, dict)
            or arguments.keys() - self.properties.keys()
            or not set(self.required) <= arguments.keys()
        ):
            return False
        for name, value in arguments.items():
            rule = self.properties[name]
            if rule["type"] == "integer":
                if type(value) is not int or not rule["minimum"] <= value <= rule["maximum"]:
                    return False
            elif not isinstance(value, str):
                return False
            elif "enum" in rule:
                if value not in rule["enum"]:
                    return False
            elif not re.fullmatch(rule["pattern"], value):
                return False
        return True


_TOOLS = {
    ReadTool.SEARCH_ITEMS: _Tool(
        "Search recent archive metadata by kind, signal type or exact frequency.",
        {
            "kind": {"type": "string", "enum": ["call", "message", "frame", "signal"]},
            "type": _TYPE,
            "hz": _HZ,
            "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            "after": {"type": "string", "pattern": CONTINUATION},
        },
    ),
    ReadTool.GET_ITEM: _Tool("Read metadata for one public item reference.", _ITEM, tuple(_ITEM)),
    ReadTool.GET_CONVERSATION: _Tool("Read conversation metadata.", _ITEM, tuple(_ITEM)),
    ReadTool.LIST_SIGNALS_AT_FREQUENCY: _Tool(
        "List recent events at an exact frequency in hertz.", {"hz": _HZ}, ("hz",)
    ),
    ReadTool.GET_SWEEP_HISTORY: _Tool(
        "Read the latest saved sweep's history at an exact frequency in hertz.",
        {"hz": _HZ},
        ("hz",),
    ),
    ReadTool.LIST_IDENTITIES: _Tool("List anonymous identity activity summaries."),
    ReadTool.GET_LIVE_STATUS: _Tool(
        "Report when live service is unset. For connected status use the native viewer."
    ),
    ReadTool.LIST_DETECTORS: _Tool("List bundled signal types.", {"type": _TYPE}),
}


def loopback(address: str) -> bool:
    """Only numeric loopback addresses are suitable for a direct MCP connection."""
    try:
        return ip_address(address).is_loopback
    except ValueError:
        return False


def _local(request: Request) -> bool:
    # Only the direct peer counts. The caller must not put this route behind a forwarding proxy.
    if request.client is None or not loopback(request.client.host):
        return False
    if any(name == "forwarded" or name.startswith("x-forwarded-") for name in request.headers):
        return False
    scheme = request.scope["scheme"]
    port = {"http": 80, "https": 443}.get(scheme)
    hosts = request.headers.getlist("host")
    if port is None or len(hosts) != 1 or (host := authority(hosts[0], port)) is None:
        return False
    if host[0] != "localhost" and not loopback(host[0]):
        return False
    origins = request.headers.getlist("origin")
    if not origins:
        return True  # Native clients need not send Origin.
    if len(origins) != 1:
        return False
    origin_scheme, separator, source = origins[0].partition("://")
    return bool(separator) and origin_scheme == scheme and authority(source, port) == host


def _json(body: Any, *, status: int = 200) -> Response:
    return Response(json.dumps(body), status, _HEADERS, "application/json")


def _error(id_: Any, code: int, message: str, *, status: int = 200) -> Response:
    return _json(
        {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}, status=status
    )


def _reject_constant(_: str) -> None:
    raise ValueError("Non-JSON number")


async def _call(params: dict[str, Any], load: Load) -> dict[str, Any] | None:
    name = params.get("name")
    if not isinstance(name, str):
        return None
    tool = _TOOLS.get(name)
    arguments = params.get("arguments", {})
    if tool is None or not tool.accepts(arguments):
        return None
    try:
        data = await read_tool(name, arguments, load, can_read=True)
    except Problem:
        return {
            "isError": True,
            "content": [{"type": "text", "text": "The viewer could not complete this read."}],
        }
    return {"content": [{"type": "text", "text": json.dumps(data)}]}


async def _dispatch(id_: str | int, method: str, params: dict[str, Any], load: Load) -> Response:
    match method:
        case "initialize":
            asked = params.get("protocolVersion")
            if not isinstance(asked, str):
                return _error(id_, -32602, "A protocol version is required.")
            result = {
                "protocolVersion": asked if asked in _VERSIONS else _VERSION,
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": {"name": "airsweeper", "version": __version__},
            }
        case "ping":
            result = {}
        case "tools/list":
            result = {
                "tools": [
                    {
                        "name": name,
                        "description": tool.description,
                        "inputSchema": tool.schema(),
                        "annotations": {"readOnlyHint": True, "openWorldHint": False},
                    }
                    for name, tool in _TOOLS.items()
                ]
            }
        case "tools/call":
            called = await _call(params, load)
            if called is None:
                return _error(id_, -32602, "Unknown tool or invalid arguments.")
            result = called
        case "resources/list":
            result = {"resources": [_RECENT]}
        case "resources/read":
            if params.get("uri") != RECENT_URI:
                return _error(id_, -32002, "Resource not found.")
            try:
                data = await read_resource(RECENT_URI, load, can_read=True)
            except Problem:
                return _error(id_, -32603, "The viewer could not complete this read.")
            result = {
                "contents": [
                    {"uri": RECENT_URI, "mimeType": "application/json", "text": json.dumps(data)}
                ]
            }
        case _:
            return _error(id_, -32601, "Method not found.")
    return _json({"jsonrpc": "2.0", "id": id_, "result": result})


async def _post(request: Request, load: Load) -> Response:
    versions = request.headers.getlist("mcp-protocol-version")
    if versions and (len(versions) != 1 or versions[0] not in _VERSIONS):
        return _error(None, -32600, "Unsupported protocol version.", status=400)
    if (
        len(types := request.headers.getlist("content-type")) != 1
        or types[0].split(";", 1)[0].strip().lower() != "application/json"
    ):
        return Response(status_code=415, headers=_HEADERS)
    raw = bytearray()
    try:
        async for chunk in request.stream():
            if len(raw) + len(chunk) > _MAX_BODY:
                return Response(status_code=413, headers=_HEADERS)
            raw.extend(chunk)
    except ClientDisconnect:
        return Response(status_code=400, headers=_HEADERS)
    try:
        body = json.loads(raw.decode(), parse_constant=_reject_constant)
    except ValueError, RecursionError:
        return _error(None, -32700, "Invalid JSON.", status=400)
    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0":
        return _error(None, -32600, "Invalid request.", status=400)
    id_, method, params = body.get("id"), body.get("method"), body.get("params", {})
    if not isinstance(method, str) or not isinstance(params, dict):
        return _error(None, -32600, "Invalid request.", status=400)
    if "id" not in body:
        # Acknowledgements are not requests. In particular, never dispatch a tool notification.
        return Response(status_code=202, headers=_HEADERS)
    if not isinstance(id_, str) and type(id_) is not int:
        return _error(None, -32600, "Invalid request ID.", status=400)
    return await _dispatch(id_, method, params, load)


def routes(
    load: Load, *, enabled: bool = False, can_read: Callable[[Request], bool] | None = None
) -> list[Route]:
    """Mount a direct-loopback `/mcp` route only when opted in.

    The loader is an in-process reader. An optional caller policy may further restrict reads;
    it cannot extend the peer, Host or Origin checks. No sessions or server event streams.
    """
    if enabled is not True:
        return []

    async def endpoint(request: Request) -> Response:
        if not _local(request) or (can_read is not None and can_read(request) is not True):
            return Response(status_code=403, headers=_HEADERS)
        if request.method != "POST":
            return Response(status_code=405, headers=_HEADERS | {"allow": "POST"})
        return await _post(request, load)

    return [Route("/mcp", endpoint, methods=["GET", "POST", "DELETE"])]
