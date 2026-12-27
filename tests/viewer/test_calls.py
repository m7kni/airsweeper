"""Conversations through the real service and database. Every call and word is invented."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from airsweeper import cli, listen_conversations
from airsweeper.config import load as load_config
from airsweeper.viewer.edits import items, store
from airsweeper.viewer.settings import resolve
from tests.viewer.data import Recording, calls, servers
from tests.viewer.test_edits import World, change
from tests.viewer.test_refresh import catch_up, load, remove

pytestmark = pytest.mark.skipif(
    os.getenv("TEST_PARADEDB") != "1", reason="set TEST_PARADEDB=1 with Docker and the search extra"
)


@pytest.fixture(scope="module")
def database() -> Iterator[tuple[Any, str]]:
    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
        for name in ("read", "edit"):
            pg.execute(f"CREATE ROLE example_{name} LOGIN")
        yield pg, dsn


@pytest.fixture
def world(database: tuple[Any, str], tmp_path: Path) -> Iterator[World]:
    """A database of its own for each test, with the invented conversations in it."""
    tmp_path.chmod(0o700)
    with servers.copy(database[1], "one_test") as dsn, servers.connect(dsn) as pg:
        pg.execute("GRANT CREATE ON DATABASE one_test TO example_edit")
        for name in ("read", "edit"):
            path = tmp_path / f"{name}.dsn"
            path.write_text(dsn.replace("user=postgres", f"user=example_{name}"))
            path.chmod(0o600)
        config = tmp_path / "viewer.toml"
        config.write_text("[viewer]\nread_dsn_file='read.dsn'\nedit_dsn_file='edit.dsn'\n")
        made = World(pg, tmp_path, config, resolve(load_config(config).viewer, tmp_path))
        made.build()
        assert cli.main(["viewer", "migrate", "--config", str(config)]) == cli.OK
        for recording in calls.recordings():
            load(made, recording)
        group(made)
        calls.transcripts(pg, keys(made))
        yield made
        for client in made.clients:
            client.__exit__(None, None, None)


@pytest.fixture
def client(world: World) -> TestClient:
    return world.browser()


def group(world: World) -> None:
    """Group the calls again, as the loader does when a harvest is quiet."""
    with world.pg.transaction():
        world.pg.execute("SET LOCAL search_path=radio,public")
        listen_conversations.rebuild(world.pg, replica=True)
    world.pg.execute("GRANT SELECT ON ALL TABLES IN SCHEMA radio TO example_read,example_edit")


def keys(world: World) -> dict[str, str]:
    """The key of each call by the name of its file, or by its status if it has no file."""
    return {
        Path(mp3).name if mp3 else status: key
        for key, mp3, status in world.pg.execute(
            "SELECT event_key,mp3,status FROM radio.call JOIN radio.event ON id=event_id"
        )
    }


def ask(client: TestClient, key: str, status: int = 200, **more: Any) -> Any:
    reply = client.get(f"/api/v1/items/{key}/conversation", params=more)
    assert reply.status_code == status, reply.text
    return reply.json()


def test_order_gaps_copies_and_states(world: World, client: TestClient) -> None:
    key = keys(world)
    found = ask(client, key["ex-lamp-three.mp3"])
    one, two, copy, three = (key[f"ex-lamp-{n}.mp3"] for n in ("one", "two", "copy", "three"))
    four = key["audio"]
    assert [call["key"] for call in found["calls"]] == [one, two, copy, three, four]
    assert [call["t"] for call in found["calls"]] == sorted(call["t"] for call in found["calls"])
    assert found["key"] == three
    assert (found["total"], found["copies"]) == (5, 1)
    assert (found["earlier"], found["later"]) == (0, 0)
    copies = {call["key"]: call["copy_of"] for call in found["calls"] if call["copy_of"]}
    assert copies in ({copy: two}, {two: copy})
    # The pauses are the ones between the times that the calls were given.
    gaps = [call["joined"] and round(call["joined"]["gap"], 2) for call in found["calls"]]
    assert gaps[0] is None and gaps[2] is None  # the first call, and the same call heard twice
    assert [gaps[1], gaps[3], gaps[4]] == [1, 1.95, 2]
    assert [call["speaker"]["value"] for call in found["calls"]] == [
        "EX-301", "EX-302", "EX-302", "EX-301", "EX-302",
    ]  # fmt: skip
    assert found["calls"][0]["to"]["value"] == calls.GROUP
    assert [call["audio"] for call in found["calls"]] == ["stored"] * 4 + ["not_stored"]
    assert [call["transcript"]["state"] for call in found["calls"]] == [
        "failed", "waiting", "waiting", "done", "not_possible",
    ]  # fmt: skip
    assert found["calls"][3]["transcript"] == {
        "state": "done", "text": calls.WORDS, "model": "model-a",
    }  # fmt: skip
    # Only what a page needs: no number of a row and no folder.
    assert "/invented" not in str(found) and "event_id" not in str(found)


def test_every_call_opens_the_same_conversation(world: World, client: TestClient) -> None:
    key = keys(world)
    lamps = [key[name] for name in key if name.startswith("ex-lamp")] + [key["audio"]]
    shown = {tuple(call["key"] for call in ask(client, one)["calls"]) for one in lamps}
    assert len(lamps) == 5 and len(shown) == 1


def test_a_link_works_after_an_earlier_call_arrives(world: World, client: TestClient) -> None:
    three = keys(world)["ex-lamp-three.mp3"]
    before = ask(client, three)
    more = calls.recordings(calls.lamp(45, "zero", source="EX-303"))[0]
    load(world, more, "2")
    assert ask(client, three)["grouping"] is None  # it is alone until the next grouping
    group(world)
    after = ask(client, three)
    assert after["key"] == three
    assert [call["key"] for call in after["calls"]][1:] == [call["key"] for call in before["calls"]]
    assert after["calls"][0]["key"] == keys(world)["ex-lamp-zero.mp3"]
    assert after["start"] < before["start"]
    # So the conversation's own number did change, and no address may hold it.
    [(number,)] = world.pg.execute(
        "SELECT id FROM radio.conversations WHERE start_utc=%s", (after["start"],)
    ).fetchall()
    assert number != before["calls"][0]["key"]


def test_a_call_that_moved_or_went(world: World, client: TestClient) -> None:
    old = keys(world)["ex-lamp-three.mp3"]
    change(client, "favourite", True, old)
    talk = calls.recordings()[0]
    moved = Recording(talk.name, talk.receiver, talk.start, talk.centre)
    for _, row in talk.rows:
        shift = 1000 if row.get("file") == "ex-lamp-three.mp3" else 0
        moved.rows.append(("calls", row | {"sample_offset": row["sample_offset"] + shift}))
    load(world, moved, "2")
    group(world)

    async def follow(conn: Any) -> None:
        await store.lock(conn)
        rows = await conn.execute("SELECT id FROM viewer.item")
        await items.reconcile(conn, [number async for (number,) in rows])

    world.run(follow)
    new = keys(world)["ex-lamp-three.mp3"]
    assert new != old
    assert ask(client, old)["key"] == new
    remove(world, "talk")
    assert ask(client, old, 404)["error"]["code"] == "no_item"


def test_the_range_of_a_search_comes_back(world: World, client: TestClient) -> None:
    three = keys(world)["ex-lamp-three.mp3"]
    q = "lantern from:2025-07-10T18:00 to:2025-07-11"
    found = ask(client, three, q=q)
    early = [call["t"] < found["from"] for call in found["calls"]]
    assert early == [True, True, True, False, False]
    assert found["calls"][-1]["t"] < found["to"]
    assert ask(client, three)["from"] is None
    assert ask(client, three, q='"not closed')["from"] is None


def test_an_encrypted_call_has_details_only(world: World, client: TestClient) -> None:
    [call] = ask(client, keys(world)["encrypted-skip"])["calls"]
    assert call["encrypted"] and call["audio"] == "encrypted"
    assert call["transcript"] == {"state": "not_possible", "text": None, "model": None}
    assert (call["speaker"]["value"], call["to"]["value"]) == ("EX-303", "EX-TG-Shut")
    assert (call["slot"], call["colour"], call["seconds"]) == (2, 5, 9)


def test_calls_without_a_conversation(world: World, client: TestClient) -> None:
    failed = ask(client, keys(world)["failed"])
    assert failed["grouping"] is None and len(failed["calls"]) == 1
    assert failed["calls"][0]["status"] == "failed"
    # As after a load that has not been grouped yet, and before the very first grouping.
    three = keys(world)["ex-lamp-three.mp3"]
    world.pg.execute("DELETE FROM radio.conversations")
    alone = ask(client, three)
    assert alone["grouping"] is None and [c["key"] for c in alone["calls"]] == [three]
    world.pg.execute("DROP TABLE radio.conversation_members,radio.conversations CASCADE")
    assert ask(client, three)["calls"] == alone["calls"]


def test_why_calls_are_together(world: World, client: TestClient) -> None:
    three = keys(world)["ex-lamp-three.mp3"]
    group = ask(client, three)["grouping"]
    version = listen_conversations.VERSION
    assert group == {"reason": "group", "uncertain": True, "version": version, "limit_seconds": 3}
    night = ask(client, keys(world)["ex-night-late.mp3"])
    assert night["grouping"]["reason"] == "channel" and night["grouping"]["limit_seconds"] == 5
    assert night["calls"][1]["joined"] == {"gap": 4, "uncertain": True}
    assert night["calls"][0]["transcript"]["state"] == "no_speech"
    world.pg.execute("INSERT INTO radio.conversation_limits VALUES('dmr',2.5)")
    assert ask(client, three)["grouping"]["limit_seconds"] == 2.5
    world.pg.execute("UPDATE radio.conversations SET version=version-1")
    old = ask(client, three)["grouping"]
    assert (old["version"], old["limit_seconds"]) == (version - 1, None)


def test_a_long_conversation_comes_in_parts(world: World, client: TestClient) -> None:
    load(world, calls.long())
    group(world)
    middle = keys(world)["ex-long-225.mp3"]
    found = ask(client, middle)
    assert found["total"] == 450 and found["earlier"] and found["later"]
    line = found["calls"]
    while found["earlier"]:
        found = ask(client, line[0]["key"], side="before")
        line = found["calls"] + line
    found = {"later": 1}
    while found["later"]:
        found = ask(client, line[-1]["key"], side="after")
        line += found["calls"]
    names = keys(world)
    assert [call["key"] for call in line] == [names[f"ex-long-{i}.mp3"] for i in range(450)]
    ask(client, middle, 400, side="up")


def test_other_items_and_two_recordings(world: World, client: TestClient) -> None:
    text = world.load("nine", ("invented", 1))["invented"]
    assert ask(client, text)["calls"] == []
    assert ask(client, "0" * 64, 404)["error"]["code"]
    three = keys(world)["ex-lamp-three.mp3"]
    world.pg.execute(
        """WITH r AS (INSERT INTO radio.recording OVERRIDING SYSTEM VALUE SELECT (jsonb_populate_record(r,jsonb_build_object(
            'id',(SELECT max(id)+1 FROM radio.recording),'uid',gen_random_uuid()))).*
            FROM radio.recording r JOIN radio.event e ON e.recording_id=r.id
            WHERE e.event_key=%(key)s RETURNING id),
        e AS (INSERT INTO radio.event OVERRIDING SYSTEM VALUE SELECT (jsonb_populate_record(e,jsonb_build_object(
            'id',(SELECT max(id)+1 FROM radio.event),'recording_id',r.id))).*
            FROM radio.event e,r WHERE e.event_key=%(key)s RETURNING id)
        INSERT INTO radio.call(event_id,status) SELECT id,'audio' FROM e""",
        {"key": three},
    )
    both = ask(client, three)
    assert both["several"] and len(both["items"]) == 2 and "calls" not in both
    for place in both["items"]:
        assert ask(client, three, recording=place["recording"])["recording"] == place["recording"]


def test_the_groups_and_radios_of_calls(world: World, client: TestClient) -> None:
    catch_up(world)
    change(client, "name", "Lamp team", subject=f"dmr-group::{calls.GROUP}")
    path = "/api/v1/calls/choices"
    every = client.get(path).json()
    assert {one["type"] for one in every["types"]} == {"dmr", "nfm"}
    assert [one["value"] for one in every["talkgroups"]] == [calls.GROUP, "EX-TG-Shut"]
    assert {one["value"] for one in every["radios"]} == {"EX-301", "EX-302", "EX-303"}
    for text in ("lamp", calls.GROUP, calls.GROUP.lower()):
        named = client.get(path, params={"talkgroup": text}).json()
        assert [one["name"] for one in named["talkgroups"]] == ["Lamp team"]
        assert "radios" not in named
    assert client.get(path, params={"radio": calls.GROUP}).json()["radios"] == []
    assert (
        client.get(path, params={"radio": "EX-301"}).json()["radios"][0]["id"]
        == "dmr-radio::EX-301"
    )
