"""Every module in this folder that has a "routes" list is served under PREFIX.

The first line of a handler's docstring is its summary in openapi.json.
"""

from __future__ import annotations

import pkgutil
from collections.abc import Iterable
from importlib import import_module
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import BaseRoute, Mount, Route

from airsweeper import __version__

PREFIX = "/api/v1"
_ERROR = {
    "type": "object",
    "required": ["error"],
    "properties": {
        "error": {
            "type": "object",
            "required": ["code", "message", "retry"],
            "properties": {
                "code": {"type": "string"},
                "message": {"type": "string"},
                "retry": {"type": "boolean"},
            },
        }
    },
}


def discover() -> list[BaseRoute]:
    found: list[BaseRoute] = [Route("/openapi.json", openapi)]
    for name in sorted(module.name for module in pkgutil.iter_modules(__path__)):
        found += getattr(import_module(f"{__name__}.{name}"), "routes", ())
    return found


def _operation(route: Route) -> dict[str, Any]:
    kinds = {"IntegerConvertor": "integer", "FloatConvertor": "number"}
    failed = {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}
    return {
        "summary": (route.endpoint.__doc__ or route.name).strip().splitlines()[0],
        "parameters": [
            {
                "name": name,
                "in": "path",
                "required": True,
                "schema": {"type": kinds.get(type(convertor).__name__, "string")},
            }
            for name, convertor in route.param_convertors.items()
        ],
        "responses": {
            "200": {"description": "The answer"},
            "default": {"description": "An error", "content": failed},
        },
    }


def _paths(routes: Iterable[BaseRoute], prefix: str = "") -> dict[str, dict[str, Any]]:
    paths: dict[str, dict[str, Any]] = {}
    for route in routes:
        if isinstance(route, Mount):
            paths |= _paths(route.routes, prefix + route.path)
        elif isinstance(route, Route):
            methods = sorted((route.methods or {"GET"}) - {"HEAD"})
            entry = paths.setdefault(prefix + route.path_format, {})
            entry |= {method.lower(): _operation(route) for method in methods}
    return paths


async def openapi(request: Request) -> JSONResponse:
    """Describe every route of this server."""
    return JSONResponse(
        {
            "openapi": "3.1.0",
            "info": {"title": "airsweeper viewer", "version": __version__},
            "paths": _paths(request.app.routes),
            "components": {"schemas": {"Error": _ERROR}},
        }
    )
