"""First words arrive even if a model previously returned punctuation."""

import os
from datetime import timedelta

import pytest
from starlette.testclient import TestClient

from tests.viewer.data import Recording, calls
from tests.viewer.test_calls import LIST, client, database, keys, world
from tests.viewer.test_edits import World
from tests.viewer.test_refresh import load

__all__ = ["client", "database", "world"]
pytestmark = pytest.mark.skipif(os.getenv("TEST_PARADEDB") != "1", reason="needs ParadeDB")


@pytest.mark.parametrize("path", ["/api/v1/search", LIST], ids=["search", "conversations"])
def test_first_words_after_punctuation(world: World, client: TestClient, path: str) -> None:
    # This call is older than the first page and belongs to neither matching conversation.
    recording = Recording(
        "first-words", "EX-Receiver-1", calls.SIX + timedelta(hours=3), calls.CHANNEL
    )
    recording.add("calls", "nfm", 5, 6, seconds=3, status="audio", file="ex-first-words.mp3")
    load(world, recording)
    names = keys(world)
    late, older, target = (
        names[name] for name in ("ex-night-late.mp3", "ex-lamp-three.mp3", "ex-first-words.mp3")
    )
    world.pg.execute(
        "UPDATE radio.transcript SET state='done',text='a lantern' WHERE event_key=%s", (late,)
    )

    def finish(model: str, priority: int, text: str) -> None:
        world.pg.execute(
            """INSERT INTO radio.transcript(event_key,model,version,state,text,attempts,
                priority,settings,run_started,source,digest)
                VALUES(%s,%s,'1','done',%s,1,%s,'{}',now(),'example','example')""",
            (target, model, text, priority),
        )

    def document_id() -> int | None:
        # Diagnostic only: the API contract need not depend on how the projection assigns IDs.
        row = world.pg.execute(
            """SELECT d.id FROM radio.document d JOIN radio.event e ON e.id=d.event_id
                WHERE e.event_key=%s AND d.part='transcript'""",
            (target,),
        ).fetchone()
        return row[0] if row else None

    def get(suffix: str = "", **params: str | int) -> dict:
        reply = client.get(path + suffix, params={"q": "has:transcript", **params})
        assert reply.status_code == 200, reply.text
        return reply.json()

    finish("model-a", 1, "...?!")
    before = document_id()
    first = get(limit=1)
    assert [row["key"] for row in first["items"]] == [late]
    assert first["after"]
    assert [row["key"] for row in get(after=first["after"])["items"]] == [older]

    finish("model-b", 2, "ring the bell")
    after = document_id()
    assert [row["key"] for row in get()["items"]] == [late, target, older]

    held = get(after=first["after"])
    assert held["complete"] and held["marker"] == first["marker"]
    count = get("/count", marker=first["marker"])["count"]
    arrivals = get("/arrivals", marker=first["marker"])
    assert ([row["key"] for row in held["items"]], count, arrivals) == (
        [older],
        2,
        {"count": 1, "state": "exact"},
    ), (
        f"first words must arrive without changing the held list (document ID: {before} -> {after}, "
        f"held count: {count}, arrivals: {arrivals['count']})"
    )
