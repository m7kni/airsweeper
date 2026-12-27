"""Validate the viewer exchanges already made by our synthetic HTTP tests."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from jsonschema import Draft202012Validator
from starlette.routing import Route
from starlette.testclient import TestClient

from airsweeper.viewer import api
from airsweeper.viewer.openapi import OPERATIONS, SCHEMAS

_VALIDATOR = Draft202012Validator({"components": {"schemas": SCHEMAS}})
_ROUTES = [route for route in api.discover() if isinstance(route, Route)]


def _check(reply: httpx.Response) -> None:
    request = reply.request
    if not request.url.path.startswith(api.PREFIX + "/") or request.method == "HEAD":
        return
    path = request.url.path.removeprefix(api.PREFIX)
    for route in _ROUTES:
        if not route.path_regex.fullmatch(path) or request.method not in (route.methods or ()):
            continue
        key = f"{request.method} {route.path_format}"
        operation = OPERATIONS[key]
        if reply.is_success:
            for param in operation["parameters"]:
                if param["in"] == "query" and param["required"]:
                    assert param["name"] in request.url.params, key
            body = operation.get("requestBody")
            if body and (request.content or body["required"]):
                schema = body["content"]["application/json"]["schema"]
                _VALIDATOR.evolve(schema=schema).validate(json.loads(request.content))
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
            schema = SCHEMAS["Error"]
        _VALIDATOR.evolve(schema=schema).validate(reply.json())
        return


@pytest.fixture(autouse=True)
def check_api(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check completed HTTP exchanges without buffering streams or changing the responses."""
    send = TestClient.send

    def checked(client: TestClient, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        reply = send(client, request, **kwargs)
        if not kwargs.get("stream"):
            _check(reply)
        return reply

    monkeypatch.setattr(TestClient, "send", checked)
