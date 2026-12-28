"""Read the same static file as a client and check it against synthetic viewer replies."""

from __future__ import annotations

import json
from dataclasses import fields
from pathlib import Path

from jsonschema import Draft202012Validator
from jsonschema.protocols import Validator
from starlette.routing import Route
from starlette.testclient import TestClient

from airsweeper.viewer import api, create_app
from airsweeper.viewer.openapi import OPERATIONS
from airsweeper.viewer.query import Filter
from tests.viewer.contract import _exact
from tests.viewer.test_app import settings
from tests.viewer.test_devices import browser
from tests.viewer.test_edits import World, nine, world
from tests.viewer.test_files import SOUND, Shop, shop

__all__ = ["browser", "shop", "world"]
pytest_plugins = ["tests.test_listen_search"]

_URL = "/api/v1/openapi.json"


def test_static_description(tmp_path: Path) -> None:
    with TestClient(create_app(settings(tmp_path)), "http://localhost") as client:
        first = client.get(_URL)
        second = client.head(_URL)
        part = client.get(_URL, headers={"Range": "bytes=0-63"})
        assert part.status_code == 206 and part.content == first.content[:64]
        assert first.headers["content-type"] == "application/json"
        assert first.headers["etag"] == second.headers["etag"]
        assert int(second.headers["content-length"]) == len(first.content)
        document = first.json()
        assert document["openapi"] == "3.1.0"
        validator = Draft202012Validator(document)
        for path in (
            "/healthz",
            "/readyz",
            "/api/v1/health",
            "/api/v1/search/fields",
            "/api/v1/live",
        ):
            reply = client.get(path)
            responses = document["paths"][path]["get"]["responses"]
            schema = responses[str(reply.status_code)]["content"]["application/json"]["schema"]
            validator.evolve(schema=schema).validate(reply.json())


def test_open_replies_and_strict_requests(tmp_path: Path) -> None:
    with TestClient(create_app(settings(tmp_path)), "http://localhost") as client:
        document = client.get(_URL).json()
        path = "/api/v1/search/fields"
        fields_reply = client.get(path).json()
    validator = Draft202012Validator(document)

    def reply(operation: dict) -> Validator:
        return validator.evolve(
            schema=operation["responses"]["200"]["content"]["application/json"]["schema"]
        )

    reply(document["paths"][path]["get"]).validate(fields_reply | {"future": True})
    resolve = document["paths"]["/api/v1/items/resolve"]["post"]
    request = validator.evolve(
        schema=resolve["requestBody"]["content"]["application/json"]["schema"]
    )
    link = {"key": "a" * 64, "recording": "b" * 32}
    request.validate({"items": [link]})
    assert not request.is_valid({"items": [link | {"future": True}]})
    assert not request.is_valid({"items": [link], "future": True})
    candidates = [link | {"future": True}, link | {"recording": "c" * 32}]
    result = {"status": "ambiguous", "candidates": candidates, "more": False, "future": True}
    reply(resolve).validate({"items": [result]})
    assert not reply(resolve).is_valid({"items": [result | {"more": "not a boolean"}]})


def test_device_reply_fields(browser: TestClient) -> None:
    document = browser.get(_URL)
    path = "/api/v1/devices"
    data = browser.get(path).json()

    def accepts(description: dict) -> bool:
        operation = description["paths"][path]["get"]
        schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
        return Draft202012Validator(description).evolve(schema=schema).is_valid(data)

    exact = json.loads(document.content, object_hook=_exact)
    assert accepts(exact)
    reception = data["devices"][0]["last_heard"]
    reception["future"] = True
    assert accepts(document.json()) and not accepts(exact)
    del reception["future"], reception["reading_state"]
    assert not accepts(document.json()) and not accepts(exact)


def test_map_with_and_without_an_archive(tmp_path: Path) -> None:
    config = settings(tmp_path, "map_file = 'invented.pmtiles'")
    path = "/api/v1/map.pmtiles"
    with TestClient(create_app(config), "http://localhost") as client:
        methods = client.get(_URL).json()["paths"][path]
        assert client.get(path).status_code == 204
        for method in ("get", "head"):
            assert "content" not in methods[method]["responses"]["204"]
        data = b"PMTiles\x03" + bytes(128)
        (tmp_path / "invented.pmtiles").write_bytes(data)
        reply = client.get(path, headers={"Range": "bytes=0-7"})
        assert reply.status_code == 206 and reply.content == data[:8]
        assert reply.headers["content-type"] in methods["get"]["responses"]["206"]["content"]


def test_live_pass_links_to_saved_recordings(world: World) -> None:
    world.load("part", ("invented", 1))
    client = world.browser()
    path = "/api/v1/live/recordings/example-run/saved"
    assert client.get(path).json() == {"recordings": []}
    [uid] = world.pg.execute(
        """UPDATE radio.recording SET setup='{"capture":{"pass_name":"example-run"}}'
        RETURNING uid"""
    ).fetchone()
    assert client.get(path).json() == {"recordings": [uid.hex]}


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
        qualified = client.get(path, params={"q": "id:example role:sender"})
        validator.evolve(schema=schema).validate(qualified.json())
        expired = client.get(path, params={"after": "expired"})
        assert expired.status_code == 410
        error = operation["responses"]["410"]["content"]["application/json"]["schema"]
        validator.evolve(schema=error).validate(expired.json())


def test_note_and_undo(world: World) -> None:
    key = nine(world)[0]
    client = world.browser()
    document = client.get(_URL).json()
    validator = Draft202012Validator(document)
    path = "/api/v1/changes"
    save = document["paths"][path]["post"]
    note = {"items": [{"key": key}], "kind": "note", "value": "Check again", "was": None}
    validator.evolve(schema=save["requestBody"]["content"]["application/json"]["schema"]).validate(
        note
    )
    made = client.post(path, json=note).json()
    validator.evolve(
        schema=save["responses"]["200"]["content"]["application/json"]["schema"]
    ).validate(made)
    turn = document["paths"][path + "/{id}/undo"]["post"]
    undone = client.post(f"{path}/{made['id']}/undo", json={}).json()
    schema = turn["responses"]["200"]["content"]["application/json"]["schema"]
    validator.evolve(schema=schema).validate(undone)
    assert undone["counts"]["undone"] == 1
    assert client.get(f"/api/v1/edits/items/{key}").json()["note"] is None


def test_registered_routes_and_fields(tmp_path: Path) -> None:
    with TestClient(create_app(settings(tmp_path)), "http://localhost") as client:
        document = client.get(_URL).json()

    described = {
        f"{method.upper()} {path.removeprefix(api.PREFIX)}"
        for path, methods in document["paths"].items()
        for method in methods
    }
    expected = set(OPERATIONS)
    expected.update("HEAD " + name[4:] for name in OPERATIONS if name.startswith("GET "))
    assert described == expected

    registered = {
        f"{method} {route.path_format}"
        for route in api.discover()
        if isinstance(route, Route)
        for method in route.methods or ()
    }
    # The shell reads its public options at the root, outside the versioned API.
    assert set(document["paths"]["/client.json"]) == {"get", "head"}
    assert registered == described - {
        "GET /client.json",
        "HEAD /client.json",
        "GET /healthz",
        "HEAD /healthz",
        "GET /readyz",
        "HEAD /readyz",
    }
    schemas = document["components"]["schemas"]
    for schema in schemas.values():
        Draft202012Validator.check_schema(schema)
    assert set(schemas["Filter"]["properties"]) == {
        {"start": "from", "end": "to"}.get(field.name, field.name) for field in fields(Filter)
    }

    visited: set[str] = set()

    def check_refs(node: object, *, reply: bool = False) -> None:
        if isinstance(node, dict):
            if reply:
                assert node.get("additionalProperties") is not False
            if "$ref" in node:
                name = node["$ref"].removeprefix("#/components/schemas/")
                assert name in schemas
                if reply and name not in visited:
                    visited.add(name)
                    check_refs(schemas[name], reply=True)
            for child in node.values():
                check_refs(child, reply=reply)
        elif isinstance(node, list):
            for child in node:
                check_refs(child, reply=reply)

    check_refs(document)
    for methods in document["paths"].values():
        for operation in methods.values():
            check_refs(operation["responses"], reply=True)


def test_audio_ranges(shop: Shop) -> None:
    key = shop.call(shop.sealed(1))
    document = shop.http.get(_URL).json()
    validator = Draft202012Validator(document)
    audio = document["paths"]["/api/v1/items/{key}/audio"]
    play = audio["get"]
    headers = {p["name"] for p in play["parameters"] if p["in"] == "header"}
    assert headers == {"Range", "If-Range"}
    part = shop.get(key, range="bytes=1-3")
    assert part.status_code == 206 and part.content == SOUND[1:4]
    described = play["responses"]["206"]
    assert set(described["headers"]) == {"ETag", "Content-Length", "Content-Range", "Accept-Ranges"}
    assert all(header in part.headers for header in described["headers"])
    assert part.headers["content-type"] in described["content"]
    assert "206" not in audio["head"]["responses"]
    past = shop.get(key, range=f"bytes={len(SOUND)}-")
    assert past.status_code == 416
    schema = play["responses"]["416"]["content"]["application/json"]["schema"]
    validator.evolve(schema=schema).validate(past.json())
    validator.evolve(schema=document["components"]["schemas"]["AudioState"]).validate(
        shop.get(key, "/state").json()
    )
