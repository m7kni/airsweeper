"""Invented families through the harvest loader, refresh, viewer and edit history."""

from collections.abc import Callable
from datetime import UTC, datetime

from airsweeper.viewer import migrate
from tests.viewer import data
from tests.viewer.test_edits import World, change, world
from tests.viewer.test_jobs import finished, start, until
from tests.viewer.test_refresh import catch_up, faint, load

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["start", "world"]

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
    assert blank["items"] == [] and blank["after"] == filtered["after"]
    assert world.pg.execute("SELECT count(*) FROM viewer_derived.unknown_signal").fetchone() == (2,)
    world.pg.execute("DROP TABLE radio.burst")
    assert client.get(URL, params={"view": "faint"}).json()["items"] == []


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
