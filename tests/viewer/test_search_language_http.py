"""Search v2 over the viewer HTTP API, on disposable invented data."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from tests.viewer.data import servers
from tests.viewer.test_edits import World, change
from tests.viewer.test_refresh import catch_up
from tests.viewer.test_search import made_world


@pytest.fixture
def language_world(tmp_path: Path) -> Iterator[World]:
    if os.getenv("TEST_PARADEDB") != "1":
        pytest.skip("set TEST_PARADEDB=1 with Docker and the search extra")
    tmp_path.chmod(0o700)
    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
        made = made_world(tmp_path, pg, dsn)
        try:
            yield made
        finally:
            for client in made.clients:
                client.__exit__(None, None, None)


def get(client: TestClient, endpoint: str, status: int = 200, **params: Any) -> dict[str, Any]:
    if isinstance(params.get("filter"), dict):
        params["filter"] = json.dumps(params["filter"])
    reply = client.get(f"/api/v1/{endpoint}", params=params)
    assert reply.status_code == status, reply.text
    return reply.json()


def test_search_v2_http_exclusion(language_world: World) -> None:
    keys = language_world.load("language-http", ("first lantern", 1), ("next lantern", 2))
    client = language_world.browser()
    change(client, "tag", True, keys["next lantern"], tag="seen")
    catch_up(language_world)
    found = get(client, "search", q="kind:message -has:tag")
    assert [row["key"] for row in found["items"]] == [keys["first lantern"]], (
        "Search ignored -has:tag and returned a tagged item"
    )
    assert (
        get(client, "messages", filter=found["filter"])["items"][0]["key"] == keys["first lantern"]
    )
    assert get(client, "search/count", filter=found["filter"], marker=found["marker"])["count"] == 1
