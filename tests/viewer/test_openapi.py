"""Read the same static file as a client and check it against synthetic viewer replies."""

from __future__ import annotations

import json
from pathlib import Path

from jsonschema import Draft202012Validator
from starlette.testclient import TestClient

from airsweeper.viewer import create_app
from tests.viewer.test_app import settings
from tests.viewer.test_edits import World, nine, world

__all__ = ["world"]
pytest_plugins = ["tests.test_listen_search"]

_URL = "/api/v1/openapi.json"


def test_static_description(tmp_path: Path) -> None:
    with TestClient(create_app(settings(tmp_path)), "http://localhost") as client:
        first = client.get(_URL)
        second = client.head(_URL)
        assert first.headers["content-type"] == "application/json"
        assert first.headers["etag"] == second.headers["etag"]
        assert int(second.headers["content-length"]) == len(first.content)
        document = first.json()
        assert document["openapi"] == "3.1.0"
        validator = Draft202012Validator(document)
        for path in ("/healthz", "/readyz", "/api/v1/health", "/api/v1/search/fields"):
            reply = client.get(path)
            responses = document["paths"][path]["get"]["responses"]
            schema = responses[str(reply.status_code)]["content"]["application/json"]["schema"]
            validator.evolve(schema=schema).validate(reply.json())


def test_search_and_resume(world: World) -> None:
    nine(world)
    with TestClient(create_app(world.settings), "http://localhost") as client:
        document = client.get(_URL).json()
        validator = Draft202012Validator(document)
        path = "/api/v1/search"
        operation = document["paths"][path]["get"]
        schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
        params = {"limit": "1", "filter": json.dumps({"kinds": ["message"]})}
        first = client.get(path, params=params).json()
        validator.evolve(schema=schema).validate(first)
        second = client.get(path, params=params | {"after": first["after"]}).json()
        validator.evolve(schema=schema).validate(second)
        assert first["marker"] == second["marker"]
        assert first["items"][0]["key"] != second["items"][0]["key"]
        expired = client.get(path, params={"after": "expired"})
        assert expired.status_code == 410
        error = operation["responses"]["410"]["content"]["application/json"]["schema"]
        validator.evolve(schema=error).validate(expired.json())
