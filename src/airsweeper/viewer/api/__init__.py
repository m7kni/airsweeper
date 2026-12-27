"""Every module in this folder that has a "routes" list is served under PREFIX.

The first line of a handler's docstring is its summary in openapi.json.
"""

from __future__ import annotations

import pkgutil
from importlib import import_module

from starlette.requests import Request
from starlette.responses import FileResponse
from starlette.routing import BaseRoute, Route

PREFIX = "/api/v1"


def discover() -> list[BaseRoute]:
    found: list[BaseRoute] = [Route("/openapi.json", openapi)]
    for name in sorted(module.name for module in pkgutil.iter_modules(__path__)):
        found += getattr(import_module(f"{__name__}.{name}"), "routes", ())
    return found


async def openapi(request: Request) -> FileResponse:
    """Describe every route of this server."""
    return FileResponse(request.app.state.openapi, media_type="application/json")
