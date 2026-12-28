"""Public lists must not depend on which reader the recording writer publishes first."""

from dataclasses import replace

import pytest

from airsweeper.listen_replace import Event, replace_reader
from tests.viewer.test_alerts import enable, inbox, post
from tests.viewer.test_edits import World, change, digest, world
from tests.viewer.test_refresh import catch_up
from tests.viewer.test_search import ask

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def _writers(world: World):
    (recording,) = world.pg.execute("""INSERT INTO radio.recording(uid,path,start)
        VALUES(gen_random_uuid(),'example','2025-01-01') RETURNING id""").fetchone()
    first, second = world.pg.execute("""INSERT INTO radio.decoder(name,version)
        VALUES('first','a'),('second','a') RETURNING id""").fetchall()
    return recording, (first[0], second[0])


def _frame(name: str, hour: int, network: str) -> Event:
    return Event(
        digest(name),
        "dmr",
        "frame",
        f"2025-01-01T{hour:02}:00:00Z",
        100000,
        {"passed": 1},
        {
            "network": network,
            "parties": [{"scheme": "dmr-radio", "value": "EX-A", "role": "sender"}],
        },
    )


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_edited_reader_time(world: World, order: tuple[int, int]) -> None:
    recording, readers = _writers(world)
    frames = [_frame("kept", 11, "one"), _frame("moved", 12, "two")]
    for index in order:
        replace_reader(world.pg, recording, readers[index], [frames[index]])
    client = world.browser()
    keys = [frame.event_key for frame in frames]
    change(client, "favourite", True, *keys)
    replace_reader(
        world.pg, recording, readers[1], [replace(frames[1], utc="2025-01-01T09:00:00Z")]
    )
    query = {"has": ["favourite"], "routine": True}
    first = ask(client, filter=query, limit=1)
    assert [item["key"] for item in first["items"]] == keys[:1]
    assert first["after"]
    last = ask(client, filter=query, limit=1, after=first["after"])
    assert [item["key"] for item in last["items"]] == keys[1:]
    assert last["after"] is None
    assert [item["key"] for item in ask(client, filter=query, limit=10)["items"]] == keys


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
@pytest.mark.parametrize("when", ["pause", "identity", "group"])
def test_shared_identity_alert(world: World, order: tuple[int, int], when: str) -> None:
    recording, readers = _writers(world)
    frames = [_frame("later", 11, "one"), _frame("earlier", 9, "two")]
    scheme = "dmr-radio"
    if when == "group":
        scheme = "dmr-group"
        for frame in frames:
            frame.fields["parties"][0].update(scheme=scheme, role="group")
    client = world.browser()
    rule = {"name": "Example", "when": when, "search": {"q": f"id:{scheme}::EX-A routine:yes"}}
    if when == "pause":
        rule["minutes"] = 30
    follow = enable(client, **rule)
    for index in order:
        replace_reader(world.pg, recording, readers[index], [frames[index]])
    catch_up(world)
    expected = frames[0 if when == "pause" else 1].event_key
    for result in (post(client, "/preview", rule), inbox(client)["Example"]["unread"]):
        assert result["count"] == 1
        assert [item["key"] for item in result["items"]] == [expected]
    if when != "pause":
        assert world.pg.execute(
            "SELECT count(*) FROM viewer.alert_key WHERE follow=%s AND left(ref,4)='who:'",
            (follow,),
        ).fetchone() == (1,)
    else:
        # The other network now has an intervening reception just before the later one.
        recent = replace(_frame("recent", 10, "two"), utc="2025-01-01T10:55:00Z")
        replace_reader(world.pg, recording, readers[1], [frames[1], recent])
        assert [item["key"] for item in post(client, "/preview", rule)["items"]] == [
            recent.event_key
        ]
