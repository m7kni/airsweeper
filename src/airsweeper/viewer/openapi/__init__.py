"""Build one static description when the viewer starts, from the routes it actually mounts."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from pathlib import Path

from starlette.convertors import FloatConvertor, IntegerConvertor, UUIDConvertor
from starlette.routing import BaseRoute, Mount, Route

from airsweeper import __version__
from airsweeper.viewer.api import PREFIX
from airsweeper.viewer.openapi import (
    collections,
    common,
    edits,
    follows,
    items,
    listening,
    recordings,
    search,
    signals,
    summaries,
    sweep,
)
from airsweeper.viewer.openapi.schema import (
    KEY,
    REC,
    UUID,
    I,
    N,
    S,
    Schema,
    enum,
    op,
    ref,
    response,
)

_SECTIONS = (
    collections,
    common,
    edits,
    follows,
    items,
    listening,
    recordings,
    search,
    signals,
    summaries,
    sweep,
)
OPERATIONS = {name: spec for section in _SECTIONS for name, spec in section.OPERATIONS.items()}
SCHEMAS = {name: spec for section in _SECTIONS for name, spec in section.SCHEMAS.items()}
_ERROR = ref("Error")
_ORIGIN = {
    "in": "header",
    "name": "Origin",
    "required": True,
    "schema": S,
    "description": "HTTP or HTTPS origin matching Host, including the port. "
    "Send Content-Type application/json even for an empty write.",
}
_PATHS = {
    "recording": REC,
    "uid": REC,
    "key": KEY,
    "side": enum("A", "B"),
    "public": UUID,
    "id": S | {"pattern": "^[A-Za-z0-9_-]{1,120}$"},
    "radio": S | {"pattern": "^[A-Za-z0-9-]{1,64}$"},
    "plane": S | {"description": "Plane name in the selected spectrum level."},
}


def _path(route: Route, name: str) -> Schema:
    match route.param_convertors[name]:
        case IntegerConvertor():
            return I | ({"minimum": 0} if name in ("level", "column", "row") else {})
        case FloatConvertor():
            return N
        case UUIDConvertor():
            return UUID
    if name == "key" and route.path.startswith(("/pictures/", "/redecode/")):
        return KEY | {"minLength": 64}
    return _PATHS.get(name, S)


def _operation(route: Route, address: str, method: str) -> Schema:
    path = address.removeprefix(PREFIX)
    # Starlette adds HEAD to GET routes. Audio explicitly ignores ranges on HEAD.
    spec = OPERATIONS.get(f"{method} {path}")
    if spec is None and method == "HEAD":
        spec = OPERATIONS.get(f"GET {path}")
    if spec is None:
        # Locally installed routes still get the router's own description.
        spec = op({})
    params = [
        {"name": name, "in": "path", "required": True, "schema": _path(route, name)}
        for name in route.param_convertors
    ]
    replies = dict(spec["responses"])
    if method not in ("GET", "HEAD"):
        params.append(_ORIGIN)
        replies["413"] = response(_ERROR, description="Send at most 2 MiB in one request.")
        replies["415"] = response(_ERROR, description="Send application/json.")
    if path.startswith(("/search", "/calls/conversations", "/messages", "/positions")):
        replies.setdefault("409", response(_ERROR, description="Conflicting search or selection."))
        replies.setdefault("410", response(_ERROR, description="List expired. Start again."))
    replies["default"] = response(
        _ERROR,
        description="Bad input (400), access refused (403), missing (404), conflict (409), "
        "internal error (500), unavailable (503) or timeout (504). Inspect error.code and retry.",
    )
    if method == "HEAD":
        replies = {
            code: {key: value for key, value in reply.items() if key != "content"}
            for code, reply in replies.items()
        }
    return {
        **spec,
        "operationId": method.lower() + "_" + re.sub(r"\W+", "_", path).strip("_"),
        "summary": (route.endpoint.__doc__ or route.name).strip().splitlines()[0],
        "parameters": params + spec["parameters"],
        "responses": replies,
    }


def _paths(routes: Iterable[BaseRoute], prefix: str = "") -> Schema:
    paths: Schema = {}
    for route in routes:
        if isinstance(route, Mount):
            paths |= _paths(route.routes, prefix + route.path)
        elif isinstance(route, Route):
            address = prefix + route.path_format
            entry = paths.setdefault(address, {})
            for method in sorted(route.methods or {"GET"}):
                entry[method.lower()] = _operation(route, address, method)
    return paths


def _reply_schemas(paths: Schema) -> Schema:
    """Open reply records, keeping typed dictionaries and strict input records intact."""
    inputs: Schema = {}

    def collect(node: object) -> None:
        if isinstance(node, list):
            for item in node:
                collect(item)
        elif isinstance(node, dict):
            if "$ref" in node:
                name = node["$ref"].split("/")[-1]
                if name not in inputs:
                    inputs[name] = SCHEMAS[name]
                    collect(inputs[name])
            for value in node.values():
                collect(value)

    operations = [operation for methods in paths.values() for operation in methods.values()]
    for operation in operations:
        collect(operation["parameters"])
        collect(operation.get("requestBody"))

    # A type such as ItemRef can occur on both sides, even inside another component.
    # Only those shared types need a second name. Never mutate the source definitions.
    components = inputs.copy()

    def reply(node: object) -> object:
        if isinstance(node, list):
            return [reply(item) for item in node]
        if not isinstance(node, dict):
            return node
        result = {key: reply(value) for key, value in node.items()}
        if node.get("additionalProperties") is False:
            result["additionalProperties"] = True
        if "$ref" in node:
            name = node["$ref"].split("/")[-1]
            target = name + "Reply" if name in inputs else name
            if target not in components:
                components[target] = {}  # Stop at recursive references.
                components[target] = reply(SCHEMAS[name])
            result.update(ref(target))
        return result

    for operation in operations:
        operation["responses"] = reply(operation["responses"])
    return components


def write(folder: str, routes: Iterable[BaseRoute]) -> Path:
    """Keep the file private to the process. It contains no settings or database rows."""
    file = Path(folder) / "openapi.json"
    paths = _paths(routes)
    schemas = _reply_schemas(paths)
    document = {
        "openapi": "3.1.0",
        "info": {"title": "airsweeper viewer", "version": __version__},
        "paths": paths,
        "components": {"schemas": schemas},
    }
    file.write_text(json.dumps(document, separators=(",", ":")))
    return file
