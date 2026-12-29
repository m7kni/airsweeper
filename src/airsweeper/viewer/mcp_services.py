"""Bind the MCP allow-list to viewer reads. Never dispatch a caller-supplied path or method."""

import json
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlencode
from uuid import UUID

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse

from airsweeper import taxonomy
from airsweeper.viewer.api import calls, identities, items, search, sweep
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.mcp_read import ReadTool, Row


async def load(app: Starlette, tool: ReadTool, arguments: Row) -> Row:
    """Return a native result for projection, never for direct transmission."""

    if app.state.db.incompatible:
        await app.state.db.check()

    async def read(
        handler: Callable[[Request], Awaitable[JSONResponse]],
        query: Row | None = None,
        **path: Any,
    ) -> dict[str, Any]:
        # Reuse the GET handlers' validation and read transactions, not a second HTTP client.
        request = Request(
            {
                "type": "http",
                "app": app,
                "method": "GET",
                "path_params": path,
                "query_string": urlencode(query or {}).encode(),
            }
        )
        response = await handler(request)
        return json.loads(bytes(response.body))

    match tool:
        case ReadTool.SEARCH_ITEMS:
            filters = {f"{k}s": [arguments[k]] for k in ("kind", "type") if k in arguments}
            if "hz" in arguments:
                filters["frequencies"] = [{"hz": arguments["hz"]}]
            query = {"filter": json.dumps(filters), "limit": arguments.get("limit", 50)}
            if "after" in arguments:
                query["after"] = arguments["after"]
            return await read(search.show, query)
        case ReadTool.GET_ITEM | ReadTool.GET_CONVERSATION:
            return await read(
                items.show if tool == ReadTool.GET_ITEM else calls.show,
                {"recording": arguments["recording"]},
                key=arguments["key"],
            )
        case ReadTool.LIST_SIGNALS_AT_FREQUENCY:
            return await read(sweep.events, {"hz": arguments["hz"]})
        case ReadTool.GET_SWEEP_HISTORY:
            latest = (await read(sweep.overview))["snapshot"]
            if not latest:
                return {}
            snapshot = UUID(latest["id"])
            found = await read(sweep.signals, {"hz": arguments["hz"]}, snapshot=snapshot)
            if not found["signals"]:
                return {}
            return await read(
                sweep.history, snapshot=snapshot, key=UUID(found["signals"][0]["key"])
            )
        case ReadTool.LIST_IDENTITIES:
            return await read(identities.show_list)
        case ReadTool.GET_LIVE_STATUS:
            # Only report an unconfigured service. A connected status read would contact
            # the radio and must stay on the native live route with its own grants and limits.
            settings = app.state.settings
            if settings.live or settings.auth is not None or "live" in settings.rate_limits:
                raise Problem("restricted_live", "Use the viewer for restricted live status.", 403)
            return {"available": False}
        case ReadTool.LIST_DETECTORS:
            # Read only the bundled catalogue. No personal or imported entries are needed.
            return {
                "entries": [
                    {"id": f"type:{key}", "type": key}
                    for key in taxonomy.load()
                    if arguments.get("type", key) == key
                ]
            }
