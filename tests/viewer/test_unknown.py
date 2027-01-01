"""Invented families through the harvest loader, refresh, viewer and edit history."""

from collections.abc import Callable
from datetime import UTC, datetime

from airsweeper.viewer import migrate
from tests.viewer import data
from tests.viewer.test_edits import World, change, world
from tests.viewer.test_jobs import finished, start, until
from tests.viewer.test_media_catalogue import CENTRE, shelf
from tests.viewer.test_refresh import catch_up, faint, load
from tests.viewer.test_signal import Bench, bench

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["bench", "shelf", "start", "world"]

URL = "/api/v1/unknown"


def family(first: int = 0, size: int = 9) -> data.Recording:
    made = data.Recording(
        "family", "EX-Receiver", datetime(2025, 10, 26, 6, tzinfo=UTC), data.SENSOR
    )
    for i in range(first, first + size):
        made.add(
            "observations",
            "unknown",
            1 + i,
            width_hz=12000 if not i else 9000,
            duration_s=0.5,
            snr_db=11 if not i else 30,
            modulation="fsk",
            symbol_rate=1200,
            deviation_hz=2000,
            repeat_seconds=5,
        )
    return made


def test_families(world: World, start: Callable) -> None:
    load(world, family())
    load(world, faint())
    catch_up(world)
    client = world.browser()

    def get(**params):
        reply = client.get(URL, params=params)
        assert reply.status_code == 200, reply.text
        return reply.json()

    energy = get(view="faint")["items"]
    assert len(energy) == 5 and all(
        "uid" in i and "key" not in i and "group" not in i for i in energy
    )
    rows = get()["items"]
    assert len(rows) == 10 and len({i["group"] for i in rows}) == 2
    group = rows[0]["group"]
    group_page = get(group=group)
    members = group_page["items"]
    assert len(members) == 9 and group_page["reference"]["key"] == members[0]["key"]
    weak = members[-1]
    assert weak["difference"] == {
        "freq_hz": 0,
        "bandwidth_hz": 3000,
        "seconds": 0,
        "snr_db": -19,
        "modulation": True,
        "symbol_rate": 0,
        "deviation_hz": 0,
        "repeat_seconds": 0,
    }
    filters = {
        "freq_hz": data.SENSOR,
        "bandwidth_hz": 12000,
        "seconds": 0.5,
        "snr_db": "10..15",
        "modulation": "FSK",
        "symbol_rate": 1200,
        "deviation_hz": 2000,
        "repeat_seconds": 5,
    }
    assert [i["key"] for i in get(**filters)["items"]] == [weak["key"]]
    for name in filters:
        assert not get(**(filters | {name: "99"}))["items"]
    assert client.get(URL, params={"snr_db": "NaN"}).status_code == 400
    start()

    def preview(source, action, **extra):
        reply = client.post(URL + "/preview", json={"group": source, "action": action, **extra})
        assert reply.status_code == 200, reply.text
        return reply.json()

    def save(plan, **edit):
        reply = client.post("/api/v1/changes", json={"selection": plan["selection"], **edit})
        assert reply.status_code == 202, reply.text
        assert until(client, reply.json()["job"], finished)["state"] == "done"
        return reply.json()["id"]

    def undo(public):
        assert client.post(f"/api/v1/changes/{public}/undo", json={}).status_code == 200

    tag = preview(group, "tag", omit=[weak])
    assert tag["items"] == 8
    save(tag, kind="tag", tag="Example", value=True)
    assert {k for (k,) in world.pg.execute("SELECT key FROM viewer.item_tag")} == {
        i["key"] for i in members[:-1]
    }
    split = preview(group, "split", omit=[weak])
    assert split["items"] == 1 and get(group=group)["items"] == members
    moved = save(split, kind="signal_group", value=split["target"])
    assert [i["key"] for i in get(group=split["target"])["items"]] == [weak["key"]]
    merge = preview(split["target"], "merge", target=group)
    assert merge["items"] == 1 and len(get(group=group)["items"]) == 8
    merged = save(merge, kind="signal_group", value=group)
    assert len(get(group=group)["items"]) == 9
    undo(merged)
    assert len(get(group=group)["items"]) == 8
    undo(moved)
    assert get(group=group)["items"] == members


def test_shape_measurements(world: World) -> None:
    made = family(size=0)
    made.add("observations", "unknown", 1, snr_db=20, duration_s=0.5, occupied_hz=3600, line_hz=450)
    made.add("observations", "unknown", 2, snr_db=21, duration_s=0.5, occupied_hz=7200, line_hz=900)
    made.add("observations", "unknown", 3, snr_db=22, duration_s=0.5)
    periodicity = {"transition_hz": 4800, "interval_ms": 32}
    made.add(
        "observations",
        "unknown",
        4,
        timing="energy",
        snr_db=3,
        duration_s=0.5,
        occupied_hz=8000,
        line_hz=1000,
        group_id="1000000:12500:4",
        facts={
            "periodicity": periodicity,
            "fragment": {"symbols": 24, "text": "omit"},
            "text": "omit",
        },
    )
    made.add("observations", "unknown", 5, timing="energy", snr_db=2, duration_s=0.5)
    load(world, made)
    catch_up(world)
    client = world.browser()

    def get(**params):
        reply = client.get(URL, params=params)
        assert reply.status_code == 200, reply.text
        return reply.json()["items"]

    assert [(i.get("occupied_hz"), i.get("line_hz")) for i in get()] == [
        (None, None),
        (7200, 900),
        (3600, 450),
    ], "clear shapes did not reach the viewer"
    assert [
        (i["occupied_hz"], i["line_hz"])
        for i in get(view="groups", occupied_hz="3600..7200", line_hz="..450")
    ] == [(3600, 450)]
    energy = get(
        view="faint", occupied_hz="8000..", line_hz=1000, levels="4..6", has_periodicity="1"
    )
    assert [(i["occupied_hz"], i["line_hz"], i["levels"], i["detail"]) for i in energy] == [
        (8000, 1000, 4, {"periodicity": periodicity, "fragment": {"symbols": 24}})
    ]
    assert [i["snr_db"] for i in get(view="faint", has_periodicity="0")] == [2]
    assert get(view="faint", levels=0) == []
    assert client.get(URL, params={"view": "faint", "has_periodicity": "yes"}).status_code == 400
    assert client.get(URL, params={"line_hz": "900..450"}).status_code == 400


def test_reload(world: World) -> None:
    load(world, family())
    catch_up(world)
    client = world.browser()
    rows = client.get(URL).json()["items"]
    group = rows[0]["group"]
    change(client, "group_name", "Example", subject=group)
    other = "ba470aaa-2418-4503-ba04-c8700334f116"
    change(client, "signal_group", other, rows[1]["key"])
    load(world, family(1), "2")
    catch_up(world)
    again = world.browser()
    page = again.get(URL).json()
    assert page["names"] == {group: "Example"}
    assert [i["key"] for i in page["items"] if i["group"] == other] == [rows[1]["key"]]
    moves = again.get(URL, params={"view": "moves", "group": group}).json()["items"]
    assert [(i["joined"], i["key"]) for i in moves] == [
        (True, page["items"][0]["key"]),
        (False, rows[-1]["key"]),
    ]
    world.pg.execute("UPDATE viewer_derived.loaded SET stamp=NULL WHERE step='unknown'")
    catch_up(world)
    assert again.get(URL, params={"view": "moves", "group": group}).json()["items"] == moves


def test_review_detects_a_swap_on_another_page(world: World) -> None:
    load(world, family(size=54))
    catch_up(world)
    client = world.browser()
    group = client.get(URL).json()["items"][0]["group"]

    def members(**extra):
        return client.get(URL, params={"group": group, **extra}).json()

    page = members()
    a, b = members(after=page["after"])["items"][:2]
    other = "ba470aaa-2418-4503-ba04-c8700334f116"
    change(client, "signal_group", other, a["key"])
    before = members()
    change(client, "signal_group", other, b["key"])
    change(client, "signal_group", None, a["key"], was=other)
    current = members()
    assert current["items"] == before["items"]
    plan = {"group": group, "action": "tag", "omit": [page["items"][0]]}
    stale = client.post(URL + "/preview", json=plan | {"membership": before.get("membership")})
    assert stale.status_code == 409
    assert world.pg.execute("SELECT count(*) FROM viewer.selection").fetchone() == (0,)
    reviewed = client.post(URL + "/preview", json=plan | {"membership": current["membership"]})
    assert reviewed.json()["items"] == 52


def test_pages_and_invalid_measurements(world: World) -> None:
    load(world, family(size=120))
    world.pg.execute("UPDATE radio.signal_shape SET deviation_hz='NaN',repeat_seconds=-1")
    world.pg.execute("UPDATE radio.event SET seconds='Infinity'")
    catch_up(world)
    client = world.browser()
    first = client.get(URL).json()
    assert first["after"] and 0 < len(first["items"]) < 120
    params = {"group": first["items"][0]["group"]}
    keys = []
    while True:
        page = client.get(URL, params=params).json()
        assert page["reference"]["key"] == first["items"][0]["key"]
        for item in page["items"]:
            keys.append(item["key"])
            for name in ("seconds", "deviation_hz", "repeat_seconds"):
                assert item[name] is None and name not in item["difference"]
        if not page["after"]:
            break
        params["after"] = page["after"]
    assert len(set(keys)) == len(keys) == 120


def test_filters_before_paging(world: World) -> None:
    load(world, family(size=56))
    load(world, faint())
    burst(world, 3300, 3, count=55)
    catch_up(world)
    client = world.browser()
    clear = client.get(URL, params={"bandwidth_hz": 12000, "modulation": "FSK"}).json()
    assert [row["snr_db"] for row in clear["items"]] == [11]
    assert clear["after"] is None
    for noise in (0, 1):
        params = {"view": "faint", "noise": noise, "bandwidth_hz": "8000..9000"}
        energy = client.get(URL, params=params).json()
        assert [row["bandwidth_hz"] for row in energy["items"]] == [9000] * 5
        assert energy["after"] is None
        missing = client.get(URL, params=params | {"symbol_rate": "0..2000"}).json()
        assert missing["items"] == [] and missing["after"] is None


def test_review_filters_and_sort(world: World) -> None:
    made = family(size=54)
    for i, (_, row) in enumerate(made.rows):
        row["snr_db"] = 80.125 - i
    load(world, made)
    load(world, faint())
    catch_up(world)
    client = world.browser()

    def get(**params):
        reply = client.get(URL, params=params)
        assert reply.status_code == 200, reply.text
        return reply.json()

    clear = get(
        receiver="EX-Receiver",
        repeating=1,
        **{"from": "2025-10-26T07:00:01+01:00", "to": "2025-10-26T06:00:03Z"},
    )
    assert [i["snr_db"] for i in clear["items"]] == [79.125, 80.125], (
        "scope must apply before display"
    )
    assert get(view="groups", repeating=1)["items"][0]["members"] == 54
    assert len(get(view="groups", repeating=1)["items"]) == 1
    assert get(view="faint", receiver="EX-Receiver")["items"] == []
    energy = get(view="faint", receiver="EX-Receiver-2", to="2025-10-26T03:02:00Z")
    (weak,) = energy["items"]
    assert weak["t"] == "2025-10-26T03:01:00.000000Z"
    detail = f"{URL}/faint/{weak['uid']}"
    place = {"at": weak["t"], "recording": weak["recording"]}
    panel = client.get(detail, params=place).raise_for_status().json()
    assert panel["snr_db"] == 3 and panel["receiver"] == "EX-Receiver-2" and "key" not in panel
    assert client.get(detail, params=place | {"at": "2025-10-26T03:01:01Z"}).status_code == 404

    found = []
    after = None
    while True:
        page = get(sort="peak", after=after)
        strengths = [i["snr_db"] for i in page["items"]]
        assert strengths == sorted(strengths, reverse=True)
        found.extend(strengths)
        after = page["after"]
        if not after:
            break
    assert sorted(found) == sorted([25, *(80.125 - i for i in range(54))])
    assert client.get(URL, params={"from": "2025-10-26T06:00:03"}).status_code == 400


def test_faint_pages(world: World) -> None:
    load(world, faint())
    load(world, family(size=1))
    # Tie both time and key at the page boundary. The recording breaks the tie.
    world.pg.execute("INSERT INTO radio.modulation(name) VALUES ('fsk') ON CONFLICT DO NOTHING")
    world.pg.execute("""INSERT INTO radio.burst(uid,t,sample_start,freq_hz,recording_id,
        seconds,bandwidth_hz,snr_db,decoder_id,empty,modulation_id)
        SELECT lpad(i::text,32,'0')::uuid,'2025-11-01',i,1000000,r.id,'NaN',-1,4,1,false,m.id
        FROM radio.recording r CROSS JOIN generate_series(1,52) i
        CROSS JOIN (SELECT id FROM radio.modulation WHERE name='fsk') m
        WHERE i<52 OR r.id=(SELECT min(id) FROM radio.recording)""")
    catch_up(world)
    client = world.browser()
    expected = world.pg.execute("""SELECT b.uid,r.uid FROM radio.burst b
        JOIN radio.recording r ON b.recording_id=r.id WHERE NOT b.empty
        ORDER BY b.t DESC,b.uid DESC,r.uid DESC""").fetchall()
    assert len(expected) == 108
    assert expected[49][0] == expected[50][0]
    params = {"view": "faint"}
    found = []
    while True:
        page = client.get(URL, params=params).json()
        found.extend((i["uid"], i["recording"]) for i in page["items"])
        if not page["after"]:
            break
        params["after"] = page["after"]
    assert found == [(uid.hex, rec.hex) for uid, rec in expected]
    filtered = client.get(URL, params={"view": "faint", "modulation": "FSK"}).json()
    assert filtered["items"][0]["seconds"] is None
    blank = client.get(URL, params={"view": "faint", "bandwidth_hz": "0..9000"}).json()
    assert [row["bandwidth_hz"] for row in blank["items"]] == [9000] * 5
    assert blank["after"] is None and filtered["after"]
    assert world.pg.execute("SELECT count(*) FROM viewer_derived.unknown_signal").fetchone() == (2,)
    world.pg.execute("DROP TABLE radio.burst")
    assert client.get(URL, params={"view": "faint"}).json()["items"] == []


# One searched channel with a floor of -60 dB, and three windows with means of 2, 2.5 and 5 dB.
LEVELS = """INSERT INTO radio.channel_level
    SELECT id,1000000,12500,'{0,3.5,8}','{4,7.5,12}','{1e-6,1e-6,1e-6}','{2,2.5,5}','{6,6,9}'
    FROM radio.recording ORDER BY id LIMIT 1"""


def burst(world: World, second: float, above: float, snr: float = 2, **change: float) -> str:
    """A 10 ms burst this far above the mean of its window. Returns its identifier."""
    row = {"seconds": 0.01, "width": 12500, "count": 1, "level": -60 + snr + above} | change
    rows = world.pg.execute(
        """INSERT INTO radio.burst(uid,t,sample_start,freq_hz,recording_id,seconds,bandwidth_hz,
            snr_db,level_db,decoder_id,empty)
        SELECT gen_random_uuid(),r.start+(%(second)s+i*1e-4)*interval '1 second',i,1000000,r.id,
            %(seconds)s,%(width)s,%(snr)s,%(level)s,1,false
        FROM (SELECT * FROM radio.recording ORDER BY id LIMIT 1) r,
            generate_series(1,%(count)s::int) i RETURNING uid""",
        row | {"second": second, "snr": snr},
    ).fetchall()
    return rows[0][0].hex


def test_likely_noise_is_marked_and_hidden(world: World) -> None:
    load(world, family(size=1))
    world.pg.execute(LEVELS)
    noise = {burst(world, 1, 0.5), burst(world, 1.1, -0.4), burst(world, 6, 1.4, snr=2.5)}
    noise.add(burst(world, 1.2, 0.5, seconds=0.1))
    kept = {
        burst(world, 2, 1.6),  # stands out from its window
        burst(world, 2.1, 0.5, seconds=0.105),  # too long
        burst(world, 9, 0.5, snr=5),  # in a window with a clear signal
        # A later harvest gives the burst its own strength, so it is not the mean of a window.
        burst(world, 2.2, 0.5, snr=2.1),
        burst(world, 20, 0.5),  # no window was measured then
        burst(world, 2.3, 0.5, width=25000),  # nor on this channel
        burst(world, 2.4, 0.5, level=float("nan")),
        burst(world, 2.5, 0.5, level=float("-inf")),
    }
    client = world.browser()

    def get(**params):
        reply = client.get(URL, params={"view": "faint", **params})
        assert reply.status_code == 200, reply.text
        return reply.json()

    page = get()
    assert {i["uid"] for i in page["items"]} == kept and page["hidden"] == 4
    assert not any("noise" in i for i in page["items"]) and page["after"] is None
    # The count follows the other filters.
    assert get(snr_db="2.4..3")["hidden"] == 1
    page = get(noise="1")
    assert page["hidden"] is None and {i["uid"] for i in page["items"]} == noise | kept
    marked = {i["uid"]: i["noise"]["above_window_db"] for i in page["items"] if "noise" in i}
    assert marked.keys() == noise
    assert sorted(round(n, 3) for n in marked.values()) == [-0.4, 0.5, 0.5, 1.4]
    assert client.get(URL).json()["hidden"] is None


def test_noise_does_not_empty_or_unbound_a_page(world: World) -> None:
    load(world, family(size=1))
    world.pg.execute(LEVELS)
    burst(world, 1, 3, count=60)
    burst(world, 2, 0.5, count=1030)
    burst(world, 3, 3, count=2)
    client = world.browser()
    expected = [
        uid.hex
        for (uid,) in world.pg.execute(
            "SELECT uid FROM radio.burst WHERE level_db>-57 ORDER BY t DESC,uid DESC"
        )
    ]
    found, sizes, params = [], [], {"view": "faint"}
    while True:
        page = client.get(URL, params=params).json()
        found.extend(i["uid"] for i in page["items"])
        sizes.append((len(page["items"]), page["hidden"]))
        if not page["after"]:
            break
        params["after"] = page["after"]
    assert found == expected
    # The first page stops after 1,000 rows. The next one fills up past the rest of the noise.
    assert sizes == [(2, 998), (50, 32), (10, 0)]
    # A sparse receiver filter, even with noise shown, may only examine a bounded slice.
    load(world, faint())
    sparse = {"view": "faint", "receiver": "EX-Receiver-2", "noise": 1}
    first = client.get(URL, params=sparse).json()
    assert first["items"] == [] and first["after"]
    more = client.get(URL, params=sparse | {"after": first["after"]}).json()
    assert [i["snr_db"] for i in more["items"]] == [3] * 5 and not more["after"]


def test_upgrade_faint_copy(world: World) -> None:
    with world.pg.transaction():
        world.pg.execute("DROP SCHEMA viewer_derived CASCADE")
        migrate.apply(world.pg, "derived", ["0006_summaries", "0033_groups"])
        world.pg.execute("""INSERT INTO unknown_signal(recording,key,t,family)
            VALUES (gen_random_uuid(),'clear',now(),gen_random_uuid()),
                   (gen_random_uuid(),'faint',now(),NULL);
            INSERT INTO unknown_move SELECT recording,key,t,family,true FROM unknown_signal
                WHERE family IS NOT NULL""")
        migrate.apply(world.pg, "derived")
        assert world.pg.execute("SELECT key FROM unknown_signal").fetchall() == [("clear",)]
        assert world.pg.execute("SELECT key FROM unknown_move").fetchall() == [("clear",)]
        assert world.pg.execute("SELECT to_regclass('unknown_faint')").fetchone() == (None,)


def test_near_tunings(world: World) -> None:
    made = family(size=0)

    def reading(hz, t=10, *, rate=1200, seconds=1, label=None):
        made.add(
            "observations",
            "unknown",
            t,
            frequency_hz=data.SENSOR + hz,
            width_hz=9000,
            duration_s=seconds,
            snr_db=20,
            modulation="fsk",
            symbol_rate=rate,
            group_id=label,
        )

    reading(0)
    reading(5, 10.1)
    # The other tuning starts first on the next burst.
    reading(5, 20)
    reading(0, 20.1)
    reading(2000, 10.2)
    reading(4000, 10.3)
    reading(12500)
    reading(11, 10.9)
    reading(12, rate=4800)
    reading(13, seconds=None)
    reading(14, label="EX-independent")
    for offset in (20000, 20004):
        reading(offset, label=f"{data.SENSOR + offset}:9000:2")
    load(world, made)
    catch_up(world)
    client = world.browser()
    items = client.get(URL).json()["items"]
    groups = {i["freq_hz"] - data.SENSOR: i["group"] for i in items}
    related = [i for i in items if i["freq_hz"] - data.SENSOR in (0, 5, 2000)]
    assert len(related) == 5 and {i["group"] for i in related} == {groups[0]}
    assert groups[20000] == groups[20004]
    assert len({groups[n] for n in (0, 4000, 12500, 11, 12, 13, 14, 20000)}) == 8
    change(client, "group_name", "Example", subject=groups[0])
    change(client, "signal_group", groups[14], related[0]["key"])
    load(world, made, "again")
    catch_up(world)
    cards = client.get(URL, params={"view": "groups"}).json()
    assert cards["names"] == {groups[0]: "Example"}
    counts = {card["group"]: card["members"] for card in cards["items"]}
    assert (counts[groups[0]], counts[groups[14]]) == (4, 2)


def test_group_without_strength_or_repeats(bench: Bench) -> None:
    bench.load(("", "observations", "unknown", CENTRE, 20, {"symbol_rate": 1200}))
    catch_up(bench.world)
    client = bench.world.browser()
    page = client.get(URL, params={"view": "groups"}).json()
    assert page["spectra"] == []
    (group,) = page["items"]
    assert group["snr_quartiles"] is None and group["repeat_counts"] == [0, 0, 0, 0]
    bench.set()
    assert client.get(URL, params={"view": "groups"}).json()["spectra"] == [bench.recording().hex]


def test_ranked_groups(world: World) -> None:
    made = family(size=56)
    for i in range(55):
        made.add(
            "observations",
            "unknown",
            200 + i,
            i + 1,
            snr_db=30 + i,
            width_hz=8000,
            duration_s=1,
            modulation="am",
            symbol_rate=1200 if i == 0 else None,
        )
    load(world, made)
    catch_up(world)
    client = world.browser()
    params = {"view": "groups"}
    page = client.get(URL, params=params).json()
    assert "spectra" not in page  # No clips root configured.
    first, patterned, strong = page["items"][:3]
    assert first["repeating"] and first["members"] == 56 and first["best_snr_db"] == 30
    assert first["snr_quartiles"] == [30, 30] and first["repeat_counts"] == [0, 56, 0, 0]
    assert patterned["repeat_counts"] == [0, 0, 0, 0]
    assert patterned["structured"] and patterned["freq_hz"] == data.SENSOR + 12500
    assert strong["best_snr_db"] == 84
    more = client.get(URL, params=params | {"after": page["after"]}).json()
    assert not more["after"]
    assert [i["freq_hz"] for i in page["items"][2:] + more["items"]] == [
        data.SENSOR + i * 12500 for i in range(55, 1, -1)
    ]
    # Reordering uses the same filtered group set, including ties across pages.
    by_count = client.get(URL, params=params | {"sort": "members"}).json()
    tail = client.get(URL, params=params | {"sort": "members", "after": by_count["after"]}).json()
    assert by_count["items"][0]["group"] == first["group"]
    assert {i["group"] for i in by_count["items"] + tail["items"]} == {
        i["group"] for i in page["items"] + more["items"]
    }
    by_freq = client.get(URL, params=params | {"sort": "frequency"}).json()
    assert [i["freq_hz"] for i in by_freq["items"]] == [data.SENSOR + i * 12500 for i in range(50)]
    filtered = client.get(URL, params=params | {"modulation": "FSK", "snr_db": "10..12"}).json()
    assert [(i["group"], i["members"]) for i in filtered["items"]] == [(first["group"], 1)]
    assert filtered["items"][0]["snr_quartiles"] == [11, 11]
    assert filtered["items"][0]["repeat_counts"] == [0, 1, 0, 0]
