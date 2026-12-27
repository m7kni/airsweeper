"""The Unknown page only hides direct overlaps and never changes the loaded events."""

from datetime import UTC, datetime

from tests.viewer import data
from tests.viewer.test_edits import World, change, world
from tests.viewer.test_refresh import catch_up, load, remove

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]

URL = "/api/v1/unknown"
HZ = data.TRUNKED + 100_000


def recording(name="test"):
    return data.Recording(name, "EX-radio", datetime(2026, 1, 1, tzinfo=UTC), data.TRUNKED)


def unknown(made, second, hz=HZ, *, width=12000, group="EX-one", timing="energy", duration=0.2):
    made.add(
        "observations",
        "unknown",
        second,
        frequency_hz=hz,
        group_id=group,
        width_hz=width,
        duration_s=duration,
        snr_db=20,
        timing=timing,
        modulation="fsk",
    )


def checked(made, second, hz=HZ, *, width=12500, duration=0.2, protocol="dmr", **fields):
    made.heard(protocol, second, frequency_hz=hz, width_hz=width, duration_s=duration, **fields)


def test_direct_only_and_measured(world: World) -> None:
    made = recording()
    checked(made, 1)
    unknown(made, 1.1, HZ + 2000)  # exactly half shared
    unknown(made, 1.1, HZ + 4000)  # cannot follow the first link
    unknown(made, 1.1, HZ - 3125)
    unknown(made, 1.100001)
    unknown(made, 0.8)
    checked(made, 2, data.TRUNKED - 500)
    unknown(made, 2, data.TRUNKED + 500)  # mirror
    checked(made, 3, width=100000)
    checked(made, 4)
    checked(made, 5, passed=False)
    checked(made, 6, duration=None, decoder="packet-dmr")
    checked(made, 7, timing="window")
    checked(made, 8, decoded={"metadata_only": True})
    checked(made, 9)
    for second in range(3, 11):
        unknown(
            made,
            second,
            width=100000 if second == 4 else 12000,
            timing="window" if second == 9 else "energy",
        )
    other = recording("other")
    checked(other, 10)
    load(world, made)
    load(world, other)
    catch_up(world)
    client = world.browser()
    hidden = client.get(URL).json()
    assert hidden["explained"] == [{"protocol": "dmr", "title": "DMR", "count": 1}]
    all_rows = client.get(URL, params={"explained": 1}).json()["items"]
    (linked,) = [item for item in all_rows if "overlap" in item]
    assert linked["freq_hz"] == HZ + 2000
    assert hidden["items"] == [item for item in all_rows if item != linked]
    assert len(all_rows) == 14
    assert world.pg.execute("SELECT count(*) FROM radio.event WHERE kind='signal'").fetchone() == (
        14,
    )
    remove(world, made.name)
    catch_up(world)
    assert not client.get(URL).json()["explained"]


def test_visibility_before_pages_and_edits(world: World) -> None:
    made = recording()
    for second in range(1, 54):
        unknown(made, second)
    unknown(made, 60, group="EX-separate")
    for second in (52, 53, 60):
        checked(made, second, HZ + 500, protocol="pocsag")
    checked(made, 53, HZ + 100, decoded={"protected": True, "text": "EX-private"})
    load(world, made, "2")
    catch_up(world)
    client = world.browser()

    def page(**params):
        reply = client.get(URL, params=params)
        assert reply.status_code == 200, reply.text
        assert "EX-private" not in reply.text
        return reply.json()

    first = page()
    assert first["items"][0]["t"].endswith("51.000000Z")
    assert len(first["items"]) == 50 and len(page(after=first["after"])["items"]) == 1
    (card,) = page(view="groups")["items"]
    assert card["members"] == 51 and "overlap" not in card
    group = card["group"]
    assert page(group=group)["reference"]["key"] == card["key"]
    shown = page(view="groups", explained=1)
    assert {x["protocol"]: x["count"] for x in shown["explained"]} == {"dmr": 1, "pocsag": 2}
    assert {x["members"] for x in shown["items"]} == {53, 1}
    ref = page(group=group, explained=1)["reference"]
    assert ref["overlap"]["protocol"] == "dmr"
    assert (
        ref["overlap"]["key"]
        == world.pg.execute(
            "SELECT event_key FROM radio.event WHERE freq_hz=%s", (HZ + 100,)
        ).fetchone()[0]
    )
    for include, total in ((False, 51), (True, 53)):
        body = {"action": "tag", "group": group, "explained": include}
        assert client.post(URL + "/preview", json=body).json()["items"] == total
    target = next(x["group"] for x in shown["items"] if x["group"] != group)
    change(client, "signal_group", target, ref["key"])
    assert not page(group=target)["items"]
    assert len(page(group=target, explained=1)["items"]) == 2
    made.rows = [row for row in made.rows if row[0] == "observations"]
    load(world, made, "3")
    catch_up(world)
    assert not page()["explained"]
    assert len(page(group=target)["items"]) == 2


def test_pager_anchors_are_not_search_windows(world: World) -> None:
    made = recording()
    checked(made, 1, protocol="flex", decoder="packet-flex", timing="frame", time_basis="frame")
    unknown(made, 1.37, duration=1.82)  # under 80% of the shorter span
    unknown(made, 1.91, duration=1)  # exactly half the checked phase
    unknown(made, 1.910001, duration=1)
    unknown(made, 2.66)  # a short burst inside a long frame
    checked(
        made,
        4,
        protocol="pocsag",
        timing="address",
        time_basis="address",
        duration=1,
        decoded={"speed": 1200},
    )
    unknown(made, 4)
    unknown(made, 4.1)  # outside the checked address word
    load(world, made)
    catch_up(world)
    page = world.browser().get(URL, params={"explained": 1}).json()
    assert [i.get("overlap", {}).get("protocol") for i in page["items"]] == [
        None,
        "pocsag",
        None,
        None,
        "flex",
        None,
    ]
