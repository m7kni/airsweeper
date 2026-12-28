"""Public lists must not depend on which reader the recording writer publishes first."""

from dataclasses import replace

import pytest

from airsweeper.listen_replace import Event, replace_reader
from tests.viewer.test_alerts import enable, inbox, post
from tests.viewer.test_devices import ask as devices
from tests.viewer.test_edits import World, change, digest, world
from tests.viewer.test_identities import ask as identity_page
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


@pytest.mark.parametrize("refreshed", [False, True])
def test_public_identity_choices(
    world: World, refreshed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from airsweeper.viewer.api import identities

    recording, readers = _writers(world)
    value = "150012500"
    radio, other = f"dmr-radio::{value}", f"nxdn-radio::{value}"

    def report(i: int, scheme: str) -> Event:
        row = _frame(f"choice-{i}", 9 + i // 12, f"network-{i}")
        row.fields["parties"][0].update(scheme=scheme, value=value)
        return replace(row, utc=f"2025-01-01T{9 + i // 12:02}:{i % 12:02}:00Z")

    frames = [report(i, "dmr-radio") for i in range(22)] + [report(22, "nxdn-radio")]
    replace_reader(world.pg, recording, readers[0], reversed(frames))
    if refreshed:
        catch_up(world)
    client = world.browser()
    given = {"identities": [{"value": value}], "routine": True}
    choices = ask(client, "/identities", filter=given)
    assert [row["id"] for row in choices["identities"]] == [radio, other]
    assert not choices["more"]
    assert [row["uses"] for row in choices["identities"]] == [
        [{"role": "sender", "kind": "frame", "events": n}] for n in (22, 1)
    ]
    # The lower edge cuts into one hour. Count the next full hour only once.
    scoped = {
        "identities": [{"id": radio}],
        "from": "2025-01-01T09:05:00Z",
        "to": "2025-01-01T11:00:00Z",
    }
    [one] = ask(client, "/identities", filter=scoped)["identities"]
    assert one["id"] == radio and one["uses"] == [{"role": "sender", "kind": "frame", "events": 17}]
    assert ask(client, q=value)["also_identities"] == [radio, other]
    assert [row["id"] for row in identity_page(client, id=other)["same_number"]] == [radio]
    monkeypatch.setattr(identities, "_MOST", 2)
    listed = identity_page(client, "", value=value)
    assert not listed["more"] and [row["id"] for row in listed["identities"]] == [radio, other]
    # The query must still include every physical party, even on small pages.
    keys = []
    params = {}
    for _ in range(6):
        page = ask(client, filter=given, limit=5, **params)
        keys.extend(row["key"] for row in page["items"])
        if not page["after"]:
            break
        params = {"after": page["after"]}
    assert keys == [row.event_key for row in reversed(frames)]
    replace_reader(
        world.pg, recording, readers[1], [report(i, f"other-{i}") for i in range(23, 42)]
    )
    many = ask(client, "/identities", filter=given)
    assert many["more"]
    assert [row["id"] for row in many["identities"]] == [
        radio,
        other,
        *(f"other-{i}::{value}" for i in range(23, 41)),
    ]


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
    follow = enable(client, 0, **rule)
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


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_dated_device_boundary(world: World, order: tuple[int, int]) -> None:
    recording, readers = _writers(world)

    def reading(index: int, hour: int, network: str) -> Event:
        sensor = {"scheme": "sensor", "value": f"EX-{index:02}", "role": "device"}
        return replace(
            _frame(f"{index}-{network}", hour, network),
            protocol="sensor",
            fields={
                "network": network,
                "parties": [sensor],
                "measurements": [{"name": "level", "value": hour, "unit": "dB"}],
            },
        )

    # The two networks share exactly the public device at the first page boundary.
    batches = [
        [reading(i, 12, "one") for i in range(2, 61)] + [reading(1, 11, "one")],
        [reading(1, 10, "two"), reading(0, 9, "two")],
    ]
    for index in order:
        replace_reader(world.pg, recording, readers[index], batches[index])
    client = world.browser()
    span = {"from": "2025-01-01T00:00:00Z"}

    def both_pages(**filters: str) -> list:
        first = devices(client, "devices", **filters)
        assert first["after"] == "sensor::EX-01"
        last = devices(client, "devices", after=first["after"], **filters)
        assert last["after"] is None
        rows = first["devices"] + last["devices"]
        assert [row["device"]["id"] for row in rows] == [
            f"sensor::EX-{i:02}" for i in range(60, -1, -1)
        ]
        return rows

    expected = both_pages()
    assert both_pages(**span) == expected
    shared = expected[-2]
    assert shared["receptions"] == shared["readings"] == 2
    assert shared["last_measured"]["value"] == 11
    catch_up(world)
    assert both_pages(**span, unit="dB") == expected
    detail = devices(client, "devices", device="sensor::EX-01", **span)
    assert detail["devices"] == [shared]
    assert [item["value"] for item in detail["recent"]] == [11, 10]
