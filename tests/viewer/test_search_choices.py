"""Search filter choices through HTTP, with actual plans on both kinds of search copy."""

from datetime import UTC, datetime

import pytest
from psycopg import AsyncCursor
from starlette.testclient import TestClient

from airsweeper import listen_search, listen_store
from airsweeper.harvest import leases, replica
from airsweeper.viewer import create_app
from tests.viewer import data
from tests.viewer.data import servers
from tests.viewer.test_app import settings

pytest_plugins = ["tests.test_listen_search"]


def _relations(node):
    if "Relation Name" in node:
        yield f"{node['Schema']}.{node['Relation Name']}"
    for child in node.get("Plans", []):
        yield from _relations(child)


@pytest.mark.parametrize("rollup", [False, True], ids=["listen_sync", "harvest"])
def test_search_choices_plan(postgres, tmp_path, monkeypatch, rollup):
    pg, dsn = postgres
    if rollup:
        pg.execute(leases.SCHEMA, prepare=False)
        replica.initialise(pg)
    else:
        listen_search.initialise(pg)
    first = data.Recording("first", "EX-First", datetime(2025, 1, 1, tzinfo=UTC), 100_000)
    second = data.Recording("second", "EX-Second", datetime(2025, 1, 2, tzinfo=UTC), 100_000)
    first.heard("pocsag", 1, decoded={"text": "First invented page"})
    first.heard("pocsag", 2, decoded={"text": "Second invented page"})
    second.heard("example", 1, passed=False, decoded={"text": "Unreadable invented page"})
    for recording in (first, second):
        path = tmp_path / f"{recording.name}.db"
        with listen_store.run(path, {}) as (db, run):
            listen_store.insert(db, run, tmp_path, recording.rows, recording.source)
        if rollup:
            uid = recording.source["uid"]
            listen_search.sync(pg, path, owner=uid, part="events", digest=uid)
        else:
            listen_search.sync(pg, path)
    pg.execute("ANALYZE")
    reader = servers.reader(pg, dsn.read_text())

    statements = []
    execute = AsyncCursor.execute

    async def capture(cursor, query, params=None, **kwargs):
        text = query.decode() if isinstance(query, bytes) else query
        if isinstance(text, str) and text.lstrip().upper().startswith(("SELECT", "WITH")):
            statements.append((text, params))
        return await execute(cursor, query, params, **kwargs)

    app = create_app(settings(tmp_path, dsn=reader))
    with TestClient(app, "http://localhost") as client, monkeypatch.context() as patch:
        patch.setattr(AsyncCursor, "execute", capture)
        response = client.get("/api/v1/search/choices")
        status = response.status_code
        if status == 404:
            # Replay the request made when opening Search before the choices route was added.
            response = client.get(
                "/api/v1/summary/counts",
                params={"from": "1970-01-01T00:00Z", "to": "2025-01-03T00:00Z"},
            )
    assert response.is_success, response.text
    relations = set()
    with pg.transaction():
        pg.execute(f"SET LOCAL ROLE {servers.READER}")
        for query, params in statements:
            [[result]] = pg.execute(f"EXPLAIN (FORMAT JSON, VERBOSE) {query}".encode(), params)
            relations.update(_relations(result[0]["Plan"]))
    assert "radio.event" not in relations, "Search filter choices planned a read of radio.event"
    assert {"radio.protocol", "radio.recording"} <= relations

    assert status == 200
    reply = response.json()
    types = {row["type"]: row for row in reply["types"]}
    receivers = {row["receiver"]: row for row in reply["receivers"]}
    assert set(types) == {"pocsag", "example"}
    assert types["pocsag"]["title"] == "POCSAG pager"
    assert set(receivers) == {"EX-First", "EX-Second"}
    if rollup:
        assert "radio.recording_activity" in relations
        assert {key: row["events"] for key, row in types.items()} == {"pocsag": 2, "example": 1}
        assert {key: row["events"] for key, row in receivers.items()} == {
            "EX-First": 2,
            "EX-Second": 1,
        }
        assert reply["kinds"] == [{"kind": "message", "events": 3}]
        assert reply["checks"] == [
            {"checked": "passed", "events": 2},
            {"checked": "failed", "events": 1},
        ]
    else:
        assert "checks" not in reply and "kinds" not in reply
        assert all("events" not in row for row in [*types.values(), *receivers.values()])


@pytest.mark.parametrize("code", ["wrong_schema", "no_copy"])
def test_choices_without_search_copy(postgres, tmp_path, code):
    pg, dsn = postgres
    reader = servers.reader(pg, dsn.read_text())
    if code == "no_copy":
        pg.execute("DROP SCHEMA radio CASCADE")
    app = create_app(settings(tmp_path, dsn=reader))
    with TestClient(app, "http://localhost") as client:
        response = client.get("/api/v1/search/choices")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == code
