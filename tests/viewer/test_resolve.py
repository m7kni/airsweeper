"""Saved links through HTTP, with invented items in a real search copy."""

from datetime import UTC, datetime
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from psycopg import AsyncCursor

from airsweeper.viewer.edits.items import relink
from tests.viewer import data
from tests.viewer.test_edits import World, change, world
from tests.viewer.test_refresh import load

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]
_PATH = "/api/v1/items/resolve"


def _recording(name: str) -> data.Recording:
    made = data.Recording(name, "EX-Receiver", datetime(2025, 1, 1, tzinfo=UTC), 170_000_000)
    made.add("calls", "dmr", 1, encrypted="yes", status="encrypted", text="must stay away")
    made.heard("example", 2, decoded={"text": "Invented message"})
    made.add("observations", "unknown", 3, snr_db=25.0, duration_s=0.5)
    return made


def test_saved_links(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    load(world, _recording("first"))
    load(world, _recording("second"))
    client = world.browser()
    rows = world.pg.execute(
        """SELECT e.kind,e.event_key,r.uid FROM radio.event e JOIN radio.recording r
        ON r.id=e.recording_id ORDER BY e.t,r.uid"""
    ).fetchall()
    assert {kind for kind, _, _ in rows} == {"call", "message", "signal"}
    first, second = rows[0][2], rows[1][2]
    # The same item keys occur in both recordings.
    world.pg.execute(
        """UPDATE radio.event e SET uid=a.uid,event_key_bytes=a.event_key_bytes FROM radio.event a
        JOIN radio.recording r ON r.id=a.recording_id WHERE r.uid=%s AND e.kind=a.kind
        AND e.recording_id<>a.recording_id""",
        (first,),
    )
    links, answers = [], []
    for kind, key, _ in rows[::2]:
        here = {"key": key, "recording": first.hex}
        there = {"key": key, "recording": second.hex}
        page = client.get(f"/api/v1/items/{key}", params={"recording": first.hex}).json()
        if kind == "call":
            assert page["encrypted"] and page["raw"] is None
        links.extend(
            [
                here | {"recording": "0" * 32},
                here,
                here | {"key": key[:32] + "0" * 32},
                there,
            ]
        )
        answers.extend(
            [
                {"status": "ambiguous", "candidates": [here, there], "more": False},
                {"status": "current", "key": page["key"], "recording": page["recording"]},
                {"status": "gone"},
                {"status": "current", **there},
            ]
        )
    document = client.get("/api/v1/openapi.json").json()
    operation = document["paths"][_PATH]["post"]
    validator = Draft202012Validator(document)
    statements = []
    execute = AsyncCursor.execute

    async def count(self: Any, query: Any, *args: Any, **kwargs: Any) -> Any:
        statements.append(str(query))
        return await execute(self, query, *args, **kwargs)

    monkeypatch.setattr(AsyncCursor, "execute", count)

    def check(items: list, expected: list) -> None:
        statements.clear()
        reply = client.post(_PATH, json={"items": items})
        assert reply.status_code == 200, reply.text
        assert reply.json() == {"items": expected}
        schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
        validator.evolve(schema=schema).validate(reply.json())
        assert len([sql for sql in statements if "event " in sql]) == 1

    check(links[:1], answers[:1])
    queries = len(statements)
    check((links * 17)[:200], (answers * 17)[:200])
    assert len(statements) == queries
    check(
        [{"key": f"{n:064x}", "recording": first.hex} for n in range(200)],
        [{"status": "gone"}] * 200,
    )
    assert len(statements) == queries
    world.pg.execute("DELETE FROM radio.recording WHERE uid=%s", (first,))
    check(links[1::4], [dict(item, status="moved") for item in links[3::4]])
    assert len(statements) == queries


def test_many_candidates_without_history(world: World) -> None:
    for n in range(21):
        world.load(f"copy-{n}", (f"example {n}", 1))
    key = world.texts()[0][1]
    world.pg.execute(
        "UPDATE radio.event SET uid=left(%s,32)::uuid,event_key_bytes=decode(%s,'hex')", (key, key)
    )
    world.pg.execute("DROP SCHEMA viewer CASCADE")
    recordings = world.pg.execute(
        "SELECT uid FROM radio.recording ORDER BY uid LIMIT 20"
    ).fetchall()
    client = world.browser()
    link = {"key": key, "recording": "0" * 32}
    reply = client.post(_PATH, json={"items": [link]})
    candidates = [{"key": key, "recording": uid.hex} for (uid,) in recordings]
    assert reply.json() == {
        "items": [{"status": "ambiguous", "candidates": candidates, "more": True}]
    }


def test_kept_key_and_limits(world: World) -> None:
    client = world.browser()
    key = world.load("one", ("example", 1))["example"]
    change(client, "note", "kept", key)
    recording = client.get(f"/api/v1/items/{key}").json()["recording"]
    new = world.load("one", ("example", 1.05), version="2")["example"]
    world.run(relink)
    assert new != key
    page = client.get(f"/api/v1/items/{key}", params={"recording": recording}).json()
    assert page["moved"] and page["key"] == new
    link = {"key": key, "recording": recording}
    moved = {"status": "moved", "key": new, "recording": recording}
    reply = client.post(_PATH, json={"items": [link, link | {"key": key[:32]}]})
    assert reply.json() == {"items": [moved, moved]}
    for items in (
        [],
        [link] * 201,
        [None],
        [{"key": key}],
        [link | {"key": 1}],
        [link | {"recording": "bad"}],
    ):
        assert client.post(_PATH, json={"items": items}).status_code == 400
    assert client.post(_PATH, json={"items": [link]}, headers={"origin": "null"}).status_code == 403
