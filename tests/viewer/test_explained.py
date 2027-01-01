"""The Unknown page hides only what a rule explains and never changes the loaded events."""

from datetime import UTC, datetime

import pytest

from airsweeper.viewer import migrate
from airsweeper.viewer.refresh import steady
from tests.viewer import data
from tests.viewer.test_edits import World, change, world
from tests.viewer.test_refresh import catch_up, load, remove

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]

URL = "/api/v1/unknown"
HZ = data.TRUNKED + 100_000


def recording(name="test", **fields):
    return data.Recording(
        name, "EX-radio", datetime(2026, 1, 1, tzinfo=UTC), data.TRUNKED, **fields
    )


def unknown(
    made,
    second,
    hz=HZ,
    *,
    width=12000,
    group="EX-one",
    timing="energy",
    duration=0.2,
    modulation="fsk",
    **fields,
):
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
        modulation=modulation,
        **fields,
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
    assert hidden["explained"] == [
        {"protocol": "dmr", "category": "protocol:dmr", "title": "DMR", "count": 1}
    ]
    all_rows = client.get(URL, params={"explained": 1}).json()["items"]
    (linked,) = [item for item in all_rows if "overlap" in item]
    assert linked["freq_hz"] == HZ + 2000
    assert (linked["overlap"]["reason"], linked["overlap"]["offset_hz"]) == ("overlap", 2000)
    category = client.get(URL, params={"category": hidden["explained"][0]["category"]})
    assert category.raise_for_status().json()["items"] == [linked]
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


def test_a_packet_radio_frame_lasts_as_long_as_its_octets(world: World) -> None:
    made = recording()
    cases = [  # protocol, speed, delay, length, explained. 60 octets last 0.1 s at 4800 bit/s
        ("il2p", 4800, -0.05, 0.2, True),  # the carrier starts before the frame
        ("ax25", 4800, 0.05, 0.2, True),
        ("ax25", 4800, 0.051, 0.2, False),  # under half of the frame
        ("fx25", 1200, 0.2, 0.2, True),  # the same octets take four times as long
        ("ax25", 0, 0, 0.1, False),
        ("dmr", 4800, 0, 0.1, False),  # a burst on a channel that is always on the air
    ]
    for i, (protocol, speed, delay, length, _) in enumerate(cases, 1):
        checked(
            made,
            i,
            protocol=protocol,
            duration=None,
            decoder=f"packet-{protocol}",
            decoded={"speed": speed, "frame_hex": "5a" * 60},
        )
        unknown(made, i + delay, duration=length)
    assert explained(world, made) == [
        (protocol, "overlap", 0) if good else None for protocol, *_, good in cases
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
    # Recreate the schema and the row from before the reasons, and so from before the clocks.
    world.pg.execute("""ALTER TABLE viewer_derived.unknown_signal
        DROP COLUMN checked_reason, DROP COLUMN checked_offset_hz, DROP COLUMN checked_clock""")
    world.pg.execute("""CREATE INDEX unknown_explanations
        ON viewer_derived.unknown_signal(checked_protocol) WHERE checked_protocol IS NOT NULL""")
    world.pg.execute("""ALTER TABLE viewer_derived.unknown_signal DROP COLUMN checked_recording;
        ALTER TABLE viewer_derived.loaded DROP COLUMN clips;
        DELETE FROM viewer_derived.migration
        WHERE name IN ('0071_explained-reason','0072_steady-lines','0073_clip-parents')""")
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


@pytest.mark.parametrize("partial", [False, True])
def test_a_pulse_train_explains_its_upper_sideband(world: World, partial: bool) -> None:
    made = recording()

    def train(second, **fields):
        values = {
            "frequency_hz": HZ,
            "width_hz": 15000,
            "duration_s": 4.3,
            "timing": "measurement",
        } | fields
        if partial:
            made.add(
                "messages",
                "pulse-12",
                second,
                passed=None,
                partial_decode={
                    "reason": "repeat_only",
                    "corrected": 0,
                    "fields": ["symbol_rate"],
                },
                decoded={
                    "frame_hex": "00aa",
                    "frame_bits": 12,
                    "symbol_rate": 472.2,
                    "repeats": 5,
                    "complete": True,
                },
                **values,
            )
            return
        made.add("observations", "pulse-12", second, **values)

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


def line(made, hz, *, seconds=60, **fields):
    """A bare carrier, cut into readings of four seconds as the harvest does."""
    for second in range(0, seconds, 4):
        fields = {"modulation": "carrier,sidebands", "group": None} | fields
        unknown(made, second, hz, duration=4, **fields)


def lines(world, made, version="1"):
    """What the page says about each frequency."""
    load(world, made, version)
    catch_up(world)
    client, found, after = world.browser(), {}, None
    while True:
        page = client.get(URL, params={"explained": 1} | ({"after": after} if after else {})).json()
        for item in page["items"]:
            match = item.get("overlap")
            found.setdefault(item["freq_hz"], set()).add(
                (match["reason"], match["clock"]) if match else None
            )
        if not (after := page["after"]):
            return found


def test_a_steady_line_needs_a_clock_that_fits(world: World) -> None:
    made = recording(minutes=1)
    fits = {
        10 * 27_000_000 + 1000: "27 MHz",
        148_500_000: "148.5 MHz",
        11 * 25_000_000 - 1000: "25 MHz",
    }
    for hz in fits:
        line(made, hz)
    other = [13 * 25_000_000 + 10_000, 12 * 25_000_000 + 6_250]
    for hz in other:  # a beacon or an idle base station looks the same but fits no clock
        line(made, hz)
    assert lines(world, made) == {hz: {("steady", clock)} for hz, clock in fits.items()} | {
        hz: {None} for hz in other
    }


def test_a_steady_line_never_stops_and_carries_nothing(world: World) -> None:
    made = recording(minutes=1)
    clock = 27_000_000
    line(made, 10 * clock, seconds=40)  # stops
    line(made, 11 * clock, symbol_rate=1200)
    line(made, 12 * clock, repeat_seconds=0.03)
    line(made, 13 * clock, modulation="fsk")
    line(made, 14 * clock, timing="window")  # no measured times
    assert set.union(*lines(world, made).values()) == {None}


def test_a_short_recording_cannot_show_a_steady_line(world: World) -> None:
    made = recording(minutes=0.2)
    line(made, 270_000_000, seconds=12)
    assert lines(world, made) == {270_000_000: {None}}


def test_two_tunings_make_one_steady_line(world: World) -> None:
    made = recording(minutes=1)
    line(made, 270_000_000, seconds=32)
    for second in range(32, 60, 4):
        unknown(made, second, 270_001_000, duration=4, modulation="carrier", group=None)
    assert lines(world, made) == {
        270_000_000: {("steady", "27 MHz")},
        270_001_000: {("steady", "27 MHz")},
    }


def test_a_line_beside_checked_frames_is_not_explained(world: World) -> None:
    made = recording(minutes=1)
    clock = 27_000_000
    for number in range(10, 14):
        line(made, number * clock)
    checked(made, 50, 10 * clock + 9_000, width=100_000)  # once, and wide
    checked(made, 50, 11 * clock - 9_000)
    checked(made, 50, 12 * clock + 9_000, passed=False)
    checked(made, 50, 13 * clock + 25_000)  # another channel
    line(made, data.TRUNKED + data.RATE // 10)
    checked(made, 50, data.TRUNKED + data.RATE // 10 + 6_250)
    found = lines(world, made)
    assert [found[number * clock] for number in range(10, 14)] == [
        {None},
        {None},
        {("steady", "27 MHz")},
        {("steady", "27 MHz")},
    ]
    assert found[data.TRUNKED + data.RATE // 10] == {None}


def test_a_line_at_a_tenth_of_the_sample_rate_is_the_receivers(world: World) -> None:
    made = recording(minutes=1)
    tenth = data.RATE // 10
    places = {1: True, -1: True, 3: True, -3: True, 2: False, 4: False}
    for step in places:
        line(made, data.TRUNKED + step * tenth)
    line(made, data.TRUNKED + tenth + 5_000)
    assert lines(world, made) == {
        data.TRUNKED + step * tenth: {("receiver", None) if own else None}
        for step, own in places.items()
    } | {data.TRUNKED + tenth + 5_000: {None}}


def test_a_packet_comes_before_a_steady_line(world: World) -> None:
    made = recording(minutes=1)
    line(made, 270_000_000)
    packet(made, 5, 270_110_000)
    unknown(made, 5, 270_000_000, duration=0.025, modulation="carrier")
    assert lines(world, made) == {270_000_000: {("steady", "27 MHz"), ("packet", None)}}


PAUSES = (3.1, 4.4, 9.2, 13.5, 21.7, 30.25, 36.6, 44.1, 52.9)


def broken(made, hz, *, pauses=PAUSES, later=0.0, pause=0.06, **fields):
    """A bare carrier that stops for a moment at each of these times."""
    fields = {"modulation": "carrier,sidebands", "group": None} | fields
    start = 0.0
    for stop in (*(p + later for p in pauses), 60.0):
        unknown(made, start, hz, duration=stop - start, **fields)
        start = stop + pause


TOGETHER = {("together", None)}


def test_lines_that_break_off_together_explain_each_other(world: World) -> None:
    made = recording(minutes=1)
    comb = [HZ + step * 37_000 for step in range(4)]
    for number, hz in enumerate(comb):
        broken(made, hz, later=0.005 * (number % 2))  # one step of the clock
    broken(made, HZ + 200_000, pauses=[p + 0.5 for p in PAUSES])  # stops at times of its own
    broken(made, HZ + 230_000, later=0.02)
    broken(made, HZ + 260_000, pause=0.09)  # stops with them but starts later
    assert lines(world, made) == dict.fromkeys(comb, TOGETHER) | {
        HZ + offset: {None} for offset in (200_000, 230_000, 260_000)
    }


def test_lines_together_need_three_others_far_apart(world: World) -> None:
    few = recording("few", minutes=1)
    for hz in (HZ, HZ + 60_000, HZ + 120_000, HZ + 129_000):  # the last two may be one line
        broken(few, hz)
    assert set.union(*lines(world, few).values()) == {None}
    near = recording("near", minutes=1)
    for step in range(5):
        broken(near, HZ + step * 20_000)  # within one wide transmitter
    load(world, near)
    assert set.union(*lines(world, few).values()) == {None}


def test_one_more_line_that_agrees_does_not_undo_an_explanation(world: World) -> None:
    made = recording(minutes=1)
    comb = [HZ + offset for offset in (0, 30_000, 60_000, 100_000)]
    extra = (
        HZ + 90_000
    )  # too close to the highest, and without it less than 100 kHz from the lowest
    for hz in (*comb, extra):
        broken(made, hz)
    assert lines(world, made) == dict.fromkeys(comb, TOGETHER) | {extra: {None}}


def test_lines_together_need_enough_real_breaks(world: World) -> None:
    made = recording(minutes=1)
    for step in range(5):
        hz = HZ + step * 60_000
        broken(made, hz, pauses=PAUSES[:7])
        line(made, hz + 1_000_000)  # never stops: its readings only meet
        for second in PAUSES:  # a short packet that shows in several cuts
            unknown(made, second, hz + 2_000_000, duration=0.02, modulation="carrier")
        broken(made, hz + 3_000_000, symbol_rate=1200)
    assert set.union(*lines(world, made).values()) == {None}


def test_a_broken_line_beside_checked_frames_is_not_explained(world: World) -> None:
    made = recording(minutes=1)
    comb = [HZ + step * 50_000 for step in range(5)]
    for hz in comb:
        broken(made, hz)
    checked(made, 50, comb[2] + 6_250)
    found = lines(world, made)
    assert found[comb[2]] == {None}
    assert all(found[hz] == TOGETHER for hz in comb if hz != comb[2])


def test_a_steady_line_is_hidden_and_comes_back_without_the_rule(world: World, monkeypatch) -> None:
    made = recording(minutes=1)
    line(made, 270_000_000)
    line(made, data.TRUNKED + data.RATE // 10)
    unknown(made, 1)
    assert len(lines(world, made)) == 3
    client = world.browser()
    page = client.get(URL).json()
    assert [item["freq_hz"] for item in page["items"]] == [HZ]
    assert [(e["protocol"], e["count"]) for e in page["explained"]] == [(None, 15), (None, 15)]
    assert len({e["title"] for e in page["explained"]}) == 2
    [card] = client.get(URL, params={"view": "groups"}).json()["items"]
    assert card["freq_hz"] == HZ
    shown = client.get(URL, params={"explained": 1}).json()["items"]
    match = next(i["overlap"] for i in shown if i["freq_hz"] == 270_000_000)
    assert (match["key"], match["protocol"], match["offset_hz"]) == (None, None, None)
    assert all(i["overlap"]["recording"] is None for i in shown if "overlap" in i)
    [stored] = world.pg.execute("""SELECT array_agg(DISTINCT p.name) FROM radio.event e
        JOIN radio.protocol p ON p.id=e.protocol_id""").fetchall()
    assert stored == (["unknown"],)

    monkeypatch.setattr(steady, "CLOCKS", {})
    assert lines(world, made, "2")[270_000_000] == {None}
    assert {i["freq_hz"] for i in client.get(URL).json()["items"]} == {HZ, 270_000_000}


def test_upgrade_explains_steady_lines_in_loaded_recordings(world: World) -> None:
    made = recording(minutes=1)
    line(made, 270_000_000)
    checked(made, 5)
    unknown(made, 5, HZ + 500)
    lines(world, made)
    # Recreate the schema and the rows from before the clocks.
    world.pg.execute("""UPDATE viewer_derived.unknown_signal SET checked_reason=NULL
        WHERE checked_key IS NULL""")
    world.pg.execute("""ALTER TABLE viewer_derived.unknown_signal DROP COLUMN checked_clock,
        DROP CONSTRAINT unknown_signal_checked_reason_check,
        ADD CONSTRAINT unknown_signal_checked_reason_check
            CHECK (checked_reason IN ('overlap','packet','sideband'))""")
    world.pg.execute("""ALTER TABLE viewer_derived.unknown_signal DROP COLUMN checked_recording;
        ALTER TABLE viewer_derived.loaded DROP COLUMN clips;
        DELETE FROM viewer_derived.migration WHERE name IN ('0072_steady-lines','0073_clip-parents')""")
    migrate.migrate(world.settings)
    [item] = world.browser().get(URL).json()["items"][:1]
    assert item["freq_hz"] == 270_000_000  # until the worker has explained it
    catch_up(world)
    page = world.browser().get(URL).json()
    assert not page["items"]
    assert sum(e["count"] for e in page["explained"]) == 16
