"""Validate the viewer exchanges already made by our synthetic HTTP tests."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

import httpx
import pytest
from jsonschema import Draft202012Validator
from jsonschema.protocols import Validator
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from airsweeper.viewer import api
from airsweeper.viewer.request_telemetry import RequestTelemetry
from airsweeper.web.app import Guard

_ROUTES = [route for route in api.discover() if isinstance(route, Route)]


def _exact(record: dict) -> dict:
    # A client may ignore future fields. Our own server must describe every field it sends,
    # including those in nested records and components. Leave typed dictionaries alone.
    if record.get("type") == "object" and "properties" in record:
        record["additionalProperties"] = False
    return record


@lru_cache(maxsize=4)
def _contract(path: Path) -> Validator:
    # Cold requests pay for decoding the entire contract. Keep one copy of repeated
    # descriptions and references per document, and no byte buffer alongside the text.
    strings: dict[str, str] = {}

    def record(fields: dict) -> dict:
        for key, value in fields.items():
            if isinstance(value, str):
                fields[key] = strings.setdefault(value, value)
        return _exact(fields)

    return Draft202012Validator(json.loads(path.read_text(encoding="utf-8"), object_hook=record))


def _check(client: TestClient, reply: httpx.Response) -> None:
    request = reply.request
    if not request.url.path.startswith(api.PREFIX + "/") or request.method == "HEAD":
        return
    path = request.url.path.removeprefix(api.PREFIX)
    for route in _ROUTES:
        if not route.path_regex.fullmatch(path) or request.method not in (route.methods or ()):
            continue
        key = api.PREFIX + route.path_format
        app = client.app
        while isinstance(app, (Guard, RequestTelemetry)):
            app = app.app
        assert isinstance(app, Starlette)
        validator = _contract(app.state.openapi)
        document = validator.schema
        assert isinstance(document, dict)
        operation = document["paths"][key][request.method.lower()]
        if reply.is_success:
            for param in operation["parameters"]:
                if param["in"] == "query" and param["required"]:
                    assert param["name"] in request.url.params, key
            body = operation.get("requestBody")
            if body and (request.content or body["required"]):
                schema = body["content"]["application/json"]["schema"]
                validator.evolve(schema=schema).validate(json.loads(request.content))
            response = operation["responses"][str(reply.status_code)]
            if reply.status_code == 204:
                assert "content" not in response and not reply.content, key
                return
            content = response["content"]
            media = reply.headers["content-type"].split(";")[0]
            schema = content[media]["schema"]
            if media != "application/json" or reply.status_code == 206:
                return
        else:
            if reply.headers.get("content-type") != "application/json":
                return
            responses = operation["responses"]
            response = responses.get(str(reply.status_code), responses["default"])
            schema = response["content"]["application/json"]["schema"]
        validator.evolve(schema=schema).validate(reply.json())
        return


@pytest.fixture(autouse=True)
def check_api(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check completed HTTP exchanges without buffering streams or changing the responses."""
    send = TestClient.send

    def checked(client: TestClient, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        reply = send(client, request, **kwargs)
        if not kwargs.get("stream"):
            _check(client, reply)
        return reply

    monkeypatch.setattr(TestClient, "send", checked)
