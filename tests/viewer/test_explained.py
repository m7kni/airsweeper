"""The Unknown page only hides direct overlaps and never changes the loaded events."""

from datetime import UTC, datetime

from airsweeper.viewer import migrate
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
    assert (linked["overlap"]["reason"], linked["overlap"]["offset_hz"]) == ("overlap", 2000)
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


def packet(made, second, hz=HZ, *, protocol="si443x", size=28, **fields):
    """A packet with no stored length, as the harvest keeps it. 28 octets last 26.7 ms here."""
    decoded = {"symbol_rate": 9600, "frame_hex": "5a" * size}
    if protocol == "paired-fsk":
        decoded["symbol_rate"] = 19200
    made.heard(
        protocol,
        second,
        frequency_hz=hz,
        width_hz=125000,
        decoder=f"packet-{protocol}",
        **{"decoded": decoded, **fields},
    )


def explained(world, made):
    """What explains each unknown signal, in order of time."""
    load(world, made)
    catch_up(world)
    items = world.browser().get(URL, params={"explained": 1}).json()["items"]
    return [
        (o["protocol"], o["reason"], o["offset_hz"]) if (o := item.get("overlap")) else None
        for item in reversed(items)
    ]


def test_a_packet_explains_energy_that_starts_and_stops_with_it(world: World) -> None:
    made = recording()
    cases = [  # offset, delay, length, explained
        (-110_000, 0, 0.025, True),
        (300_000, 0, 0.025, True),
        (300_001, 0, 0.025, False),
        (-110_000, -0.01, 0.035, True),
        (-110_000, -0.011, 0.035, False),  # on the air before the packet
        (-110_000, 0.01, 0.0265, True),
        (-110_000, 0.01, 0.0268, False),  # and after it
        (-110_000, 0.005, 0.011, True),
        (-110_000, 0.005, 0.01, False),  # too short to follow the packet
    ]
    for i, (offset, delay, length, _) in enumerate(cases, 1):
        packet(made, i)
        unknown(made, i + delay, HZ + offset, width=125000, duration=length)
    assert explained(world, made) == [
        ("si443x", "packet", offset) if good else None for offset, _, _, good in cases
    ]
    hidden = world.browser().get(URL).json()
    assert len(hidden["items"]) == sum(not good for *_, good in cases)


def test_each_packet_type_has_its_own_reach_and_length(world: World) -> None:
    made = recording()
    packet(made, 1, protocol="paired-fsk", size=43)  # 21.25 ms
    unknown(made, 1, HZ + 160_000, width=125000, duration=0.01)
    packet(made, 2, protocol="paired-fsk", size=43)
    unknown(made, 2, HZ + 160_001, width=125000, duration=0.01)
    lora = {"factor": 5, "symbol_rate": 3906.25, "coding_rate": "4/5", "payload_bytes": 52}
    packet(made, 3, protocol="lora", decoded=lora)  # 33.9 ms
    unknown(made, 3, HZ - 400_000, width=250000, duration=0.04)
    packet(made, 4, protocol="lora", decoded=lora | {"payload_bytes": 16})  # 15.9 ms
    unknown(made, 4, HZ - 400_000, width=250000, duration=0.04)
    slow = {"factor": 11, "symbol_rate": 122.0703125, "coding_rate": "4/5", "payload_bytes": 49}
    packet(made, 5, protocol="lora", decoded=slow)  # 534.5 ms
    unknown(made, 5, HZ - 1000, width=250000, duration=0.54)
    packet(made, 6, protocol="lora", decoded={"factor": 5})  # its length cannot be worked out
    unknown(made, 6, width=250000, duration=0.02)
    drift = slow | {"symbol_rate": 125_000 / 2**11}  # 16.4 ms symbols carry two bits fewer
    packet(made, 7, protocol="lora", decoded=drift)  # 1.233 s
    unknown(made, 7, HZ - 1000, width=250000, duration=1.23)
    long = {"factor": 9, "symbol_rate": 125_000 / 2**9, "coding_rate": "4/5", "payload_bytes": 19}
    packet(made, 9, protocol="lora", decoded=long, duration_s=0.2017)  # twelve preamble symbols
    unknown(made, 9, HZ - 1000, width=250000, duration=0.2)
    assert explained(world, made) == [
        ("paired-fsk", "packet", 160_000),
        None,
        ("lora", "packet", -400_000),
        None,
        ("lora", "packet", -1000),
        None,
        ("lora", "packet", -1000),
        ("lora", "packet", -1000),
    ]


def test_a_packet_without_kept_octets_explains_by_their_number(world: World) -> None:
    made = recording()
    long = {"symbol_rate": 15625, "payload_bytes": 17}  # 23.1 ms
    cases = [
        (long, 300_000, 0.032),
        (long | {"payload_bytes": 14}, 300_000, 0.032),  # 20.0 ms, so on the air for longer
        ({"symbol_rate": 15625}, 300_000, 0.02),  # its length cannot be worked out
        (long, 300_001, 0.02),
    ]
    for i, (kept, offset, length) in enumerate(cases, 1):
        packet(made, i, protocol="manchester-7812", decoded=kept)
        unknown(made, i, HZ + offset, width=125000, duration=length)
    assert explained(world, made) == [("manchester-7812", "packet", 300_000), None, None, None]


def test_upgrade_serves_no_explanation_without_its_reason(world: World) -> None:
    made = recording()
    checked(made, 1)
    unknown(made, 1, HZ + 500)
    assert explained(world, made) == [("dmr", "overlap", 500)]
    # Recreate the schema and the row from before the reasons.
    world.pg.execute("""ALTER TABLE viewer_derived.unknown_signal
        DROP COLUMN checked_reason, DROP COLUMN checked_offset_hz""")
    world.pg.execute("DELETE FROM viewer_derived.migration WHERE name='0071_explained-reason'")
    migrate.migrate(world.settings)
    client = world.browser()
    [item] = client.get(URL, params={"explained": 1}).json()["items"]
    assert "overlap" not in item  # until the worker has explained it again
    catch_up(world)
    [item] = client.get(URL, params={"explained": 1}).json()["items"]
    assert (item["overlap"]["reason"], item["overlap"]["offset_hz"]) == ("overlap", 500)


def test_only_a_checked_packet_and_the_nearest_one_explains(world: World) -> None:
    made = recording()
    lora = {"factor": 5, "symbol_rate": 3906.25, "coding_rate": "4/5", "payload_bytes": 52}
    packet(made, 1, protocol="lora", decoded=lora, passed=False)  # only a passed one keeps bytes
    unknown(made, 1, HZ + 50_000, duration=0.025)
    packet(made, 2, protocol="toyota-tpms")  # no rule for this type
    unknown(made, 2, HZ + 50_000, duration=0.025)
    packet(made, 3, timing="window", time_basis="", decoded={"symbol_rate": 9600})  # no octets
    unknown(made, 3, HZ + 50_000, duration=0.025)
    packet(made, 4, HZ + 200_000)
    packet(made, 4, HZ + 20_000)
    unknown(made, 4, HZ + 50_000, duration=0.025)
    packet(made, 5, HZ + 1000)
    checked(made, 5, HZ + 2000, duration=0.025, protocol="pocsag")
    unknown(made, 5, HZ, duration=0.025)  # a direct match comes first
    unknown(made, 6, HZ + 50_000, duration=0.025, timing="window")
    packet(made, 6)
    other = recording("other")
    unknown(other, 7, HZ + 50_000, duration=0.025)
    packet(made, 7)
    load(world, other)
    assert explained(world, made) == [
        None,
        None,
        None,
        ("si443x", "packet", 30_000),
        ("pocsag", "overlap", -2000),
        None,
        None,
    ]


def test_a_pulse_train_explains_its_upper_sideband(world: World) -> None:
    made = recording()

    def train(second, **fields):
        made.add(
            "observations",
            "pulse-12",
            second,
            **{
                "frequency_hz": HZ,
                "width_hz": 15000,
                "duration_s": 4.3,
                "timing": "measurement",
            }
            | fields,
        )

    train(10)
    for second, offset in (
        (9.9, 4900),  # before the train
        (10.05, 3000),
        (12, 4900),
        (14.27, 6500),
        (14.29, 4900),  # runs on after it
        (13, -4900),  # the lower sideband
        (13.1, 2999),
        (13.2, 6501),
    ):
        unknown(made, second, HZ + offset, width=9800, duration=0.03)
    train(20, timing="window")
    unknown(made, 21, HZ + 4900, width=9800, duration=0.03)
    assert explained(world, made) == [
        None,
        ("pulse-12", "sideband", 3000),
        ("pulse-12", "sideband", 4900),
        None,
        None,
        None,
        ("pulse-12", "sideband", 6500),
        None,
        None,
    ]
