"""Daily pages from invented recordings through the real importer and API."""

from datetime import UTC, datetime, timedelta
from time import perf_counter
from uuid import UUID

import pytest
from psycopg import AsyncCursor
from psycopg.errors import InsufficientPrivilege
from starlette.testclient import TestClient

from airsweeper.harvest import replica
from airsweeper.viewer import migrate
from airsweeper.viewer.db import Database
from airsweeper.viewer.refresh import day as daily
from tests.viewer import data
from tests.viewer.data import Recording, calls
from tests.viewer.data.unusual import HZ, START, weeks
from tests.viewer.test_calls import group, keys
from tests.viewer.test_edits import World, world
from tests.viewer.test_refresh import catch_up, load, on, remove
from tests.viewer.test_unknown import family

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def publish(world: World) -> None:
    catch_up(world)
    on(world, daily.regroup)

    async def run(db: Database) -> None:
        for _ in range(20):
            if not await daily.publish(db):
                return
        raise AssertionError("The day pages did not catch up.")

    on(world, run)


def read(client: TestClient, day: str = "2026-04-11", **params) -> dict:
    reply = client.get("/api/v1/day", params={"date": day, **params})
    assert reply.status_code == 200, reply.text
    return reply.json()


def test_calendar_and_missing_day(world: World) -> None:
    client = world.browser()
    missing = read(client)
    assert missing["state"] == "absent" and not missing["calendar"]
    assert missing["from"].startswith("2026-04-10T23:")
    assert missing["to"].startswith("2026-04-11T23:")
    assert client.get("/api/v1/day?date=2026-02-30").status_code == 400
    for rec in weeks():
        load(world, rec)
    latest = client.get("/api/v1/day").json()
    assert latest["date"] == "2026-04-11" and latest["state"] == "pending"
    publish(world)
    data = read(client)
    assert data["state"] == "ready"
    assert data["calendar"] == ["2026-04-04", "2026-04-11"]
    assert client.get("/api/v1/day").json()["date"] == "2026-04-11"
    assert data["page"]["seconds"] == 7200
    assert data["page"]["counts"]["message"] == 22
    busiest = data["page"]["channels"][0]
    assert busiest["hz"] == HZ
    assert busiest["rate"] == 4 and busiest["normal"] == 1
    assert busiest["past_days"] == 4 and busiest["past_seconds"] == 14400
    # Another radio covering the same time adds no listening time.
    extra = Recording("late", "EX-B", START - timedelta(weeks=1), HZ, 30)
    for i in range(12):
        extra.heard("dmr", i, decoded={"text": f"earlier {i}"})
    load(world, extra)
    publish(world)
    assert read(client)["page"]["channels"][0]["normal"] == 4
    assert read(client, "2026-04-04")["page"]["seconds"] == 1800
    extra.rows.clear()
    extra.heard("dmr", 2, decoded={"text": "replacement"})
    load(world, extra, "2")
    publish(world)
    assert read(client)["page"]["channels"][0]["normal"] == 1.25
    remove(world, "late")
    publish(world)
    assert read(client)["page"]["channels"][0]["normal"] == 1


def test_quiet_band_missing_time_and_clock_changes(world: World) -> None:
    client = world.browser()
    for i in range(3):
        rec = Recording(f"prior-{i}", "EX-A", START - timedelta(days=i), HZ, 60)
        if not i:
            rec.heard("example", 1, decoded={"text": "invented"})
        else:
            # Recorded on the chosen channel, with activity only on the next channel.
            rec.heard("example", 1, channel=1, decoded={"text": "invented"})
        load(world, rec)
    unrelated = Recording("elsewhere", "EX-B", START - timedelta(days=5), HZ * 2, 120)
    unrelated.heard("example", 1, decoded={"text": "different band"})
    load(world, unrelated)
    cross = Recording("quiet", "EX-B", datetime(2025, 10, 25, 22, 30, tzinfo=UTC), HZ, 180)
    cross.heard("example", 1, decoded={"text": "before midnight"})
    load(world, cross)
    catch_up(world)
    assert read(client)["state"] == "pending"
    publish(world)
    [now] = read(client)["page"]["channels"]
    [uncovered] = read(client)["page"]["absent"]
    assert uncovered["low"] < HZ * 2 < uncovered["high"] and uncovered["seconds"] == 7200
    assert (now["rate"], now["normal"], now["past_seconds"], now["past_days"]) == (1, 0, 7200, 2)
    assert read(client, "2026-04-10")["page"]["channels"][0]["normal"] is None
    quiet = read(client, "2025-10-26")
    assert quiet["from"].startswith("2025-10-25T23:") and quiet["to"].startswith("2025-10-27T00:")
    assert quiet["page"]["seconds"] == 9000 and not quiet["page"]["channels"]
    assert quiet["page"]["bands"][0]["seconds"] == 9000
    assert quiet["page"]["bands"][0]["heard"] == 0
    assert read(client, "2025-10-27")["state"] == "absent"
    spring = read(client, "2026-03-29")
    assert spring["from"].startswith("2026-03-29T00:") and spring["to"].startswith("2026-03-29T23:")
    world.pg.execute(
        "UPDATE radio.recording SET seconds=NULL WHERE uid=%s", (rec.source["uid"][:32],)
    )
    world.pg.execute(
        "UPDATE radio.batch SET copied=now() WHERE recording_id=(SELECT id FROM radio.recording WHERE uid=%s)",
        (rec.source["uid"][:32],),
    )
    publish(world)
    assert read(client, "2026-04-09")["page"]["incomplete"] == 1
    assert read(client, "2026-04-09")["page"]["channels"][0]["rate"] is None
    assert read(client)["page"]["channels"][0]["normal"] is None


def test_first_sight_moves_between_distant_days_and_back(world: World) -> None:
    def found(name: str, delta: int) -> Recording:
        rec = family()
        rec.name = name
        rec.start -= timedelta(days=delta)
        for _, row in rec.rows:
            row["utc"] = (datetime.fromisoformat(row["utc"]) - timedelta(days=delta)).isoformat()
        rec.heard(
            "example",
            400,
            decoded={"type": "test"},
            parties=[
                {"role": "group", "scheme": "dmr-group", "value": "EX-New"},
                {"role": "device", "scheme": "example-sensor", "value": "EX-Blue"},
            ],
        )
        return rec

    load(world, found("last", 0))
    publish(world)
    client = world.browser()
    day = "2025-10-26"
    first = read(client, day)["page"]["first"]
    assert first["talkgroup"]["items"][0]["id"] == "dmr-group::EX-New"
    assert first["device"]["items"][0]["id"] == "example-sensor::EX-Blue"
    assert [x["value"] for x in first["protocol"]["items"]] == ["example"]
    [signal] = first["unknown"]["items"]
    assert (
        client.get(f"/api/v1/items/{signal['key']}?recording={signal['rec']}").json()["kind"]
        == "signal"
    )
    load(world, found("earliest", 60))
    publish(world)
    assert all(part["total"] == 0 for part in read(client, day)["page"]["first"].values())
    assert read(client, "2025-08-27")["page"]["first"]["device"]["total"] == 1
    remove(world, "earliest")
    publish(world)
    assert read(client, day)["page"]["first"] == first
    assert read(client, "2025-08-27")["state"] == "absent"


def test_one_failed_day_does_not_hold_up_the_next(world: World) -> None:
    rec, previous = weeks()[:2]
    load(world, rec)
    publish(world)
    pg = world.pg
    chosen = "2026-04-11"

    def stored() -> tuple:
        return pg.execute(
            "SELECT built,body,due FROM viewer_derived.day_page WHERE day=%s", (chosen,)
        ).fetchone()

    built, body, _ = stored()
    rec.heard("example", 700, decoded={"text": "arrived later"})
    load(world, rec, "2")
    catch_up(world)
    load(world, previous)
    catch_up(world)
    # Choose the old page first regardless of the precision of the fixture's clock.
    pg.execute(
        "UPDATE viewer_derived.day_page SET due=now()-interval '1 hour' WHERE day=%s", (chosen,)
    )
    pg.execute("REVOKE SELECT ON radio.call FROM example_edit")
    with pytest.raises(InsufficientPrivilege):
        on(world, daily.publish)
    pg.execute("GRANT SELECT ON radio.call TO example_edit")
    assert stored()[:2] == (built, body), "A failed build changed the last good page"
    (delay,) = pg.execute(
        "SELECT due-now() FROM viewer_derived.day_page WHERE day=%s", (chosen,)
    ).fetchone()
    assert timedelta(minutes=4) < delay < timedelta(minutes=6), (
        "Failed days still retry every minute"
    )
    first_due = stored()[2]
    # Another load marks the day dirty without making it eligible ahead of its retry.
    rec.heard("example", 701, decoded={"text": "also arrived later"})
    load(world, rec, "3")
    catch_up(world)
    assert stored() == (built, body, first_due)
    assert on(world, daily.publish)
    assert not on(world, daily.publish)
    client = world.browser()
    assert read(client, chosen)["state"] == "pending"
    assert read(client, "2026-04-04")["state"] == "ready"
    pg.execute("UPDATE viewer_derived.day_page SET due=now() WHERE day=%s", (chosen,))
    assert on(world, daily.publish)
    assert stored()[2] is None
    fresh = read(client, chosen)
    assert fresh["state"] == "ready"
    assert fresh["page"]["counts"]["message"] == body["counts"]["message"] + 2
    rec.heard("example", 702, decoded={"text": "new work"})
    load(world, rec, "4")
    catch_up(world)
    assert on(world, daily.publish), "A good build did not clear the retry delay"


def _device_day() -> Recording:
    rec = Recording("busy-day", "EX-A", START, HZ)
    sensor = {"scheme": "ramses2", "value": "EX-A"}
    rec.heard("ramses2", 10, parties=[
        {**sensor, "role": "address-0"}, {**sensor, "role": "address-1"},
        {**sensor, "role": "address-1", "network": "second"},
    ])  # fmt: skip
    # The legacy role can be on a different network party with the same public identity.
    rec.heard("ramses2", 20, decoded={"text": "invented"}, parties=[
        {**sensor, "role": "address-0"}, {**sensor, "role": "device", "network": "second"},
    ])  # fmt: skip
    rec.heard("example", 30, parties=[{**sensor, "role": "address-0"}])
    rec.add("observations", "dme", 40, parties=[
        {"scheme": "nav-ident", "value": "EX-A", "role": "sender"},
        {"scheme": "ramses2", "value": "EX-A", "role": "sender"},
    ])  # fmt: skip
    rec.heard("example", 50, parties=[{"scheme": "sensor", "value": "EX-C", "role": "device"}])
    return rec


def test_busy_day_device_work(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    rec = _device_day()
    load(world, rec)
    publish(world)
    client = world.browser()
    chosen = "2026-04-11"
    small = read(client, chosen)["page"]
    assert small["devices"] == [
        {"id": "ramses2::EX-A", "scheme": "ramses2", "value": "EX-A", "reports": 2, "total": 3},
        {"id": "nav-ident::EX-A", "scheme": "nav-ident", "value": "EX-A", "reports": 1, "total": 3},
        {"id": "sensor::EX-C", "scheme": "sensor", "value": "EX-C", "reports": 1, "total": 3},
    ]
    assert [(it["id"], it["t"]) for it in small["first"]["device"]["items"]] == [
        ("ramses2::EX-A", "2026-04-11T18:00:10.000000Z"),
        ("nav-ident::EX-A", "2026-04-11T18:00:40.000000Z"),
        ("sensor::EX-C", "2026-04-11T18:00:50.000000Z"),
    ]
    pg = world.pg
    pg.execute(
        """INSERT INTO radio.protocol(name,family)
        SELECT 'example-noise-'||n,'example' FROM generate_series(0,23) n;
        INSERT INTO radio.event(t,sample_start,freq_hz,uid,event_key_bytes,recording_id,
            protocol_id,decoder_id,kind,checked)
        SELECT t,1000000000+i,freq_hz,left(digest,32)::uuid,decode(digest,'hex'),recording_id,
            k.id,decoder_id,'frame','passed'
        FROM radio.event CROSS JOIN (
            SELECT i,encode(sha256(int8send(i)),'hex') digest FROM generate_series(1,24000) i
        ) noise JOIN radio.protocol k ON k.name='example-noise-'||(i%24)
        WHERE t='2026-04-11T18:00:30Z';
        INSERT INTO radio.event_party(event_id,party_id,role,t)
        SELECT e.id,a.party_id,'address-0',e.t FROM radio.event e
        JOIN radio.event sample ON sample.t=e.t AND sample.sample_start<1000000000
        JOIN radio.event_party a ON a.event_id=sample.id WHERE e.sample_start>1000000000;
        ANALYZE radio.frame; ANALYZE radio.frame_202604; ANALYZE radio.protocol;
        ANALYZE radio.event_party; ANALYZE radio.hot_event;""",
        prepare=False,
    )

    execute = AsyncCursor.execute
    plans = {}

    async def measure(cursor, query, *args, **kwargs):
        key = None
        sql = query.encode() if isinstance(query, str) else query
        if isinstance(sql, bytes):
            if sql.startswith(b"INSERT INTO viewer_derived.day_seen\n"):
                key = "recording"
            elif b"sum(events)::bigint AS reports" in sql and b"viewer_derived.party_hour" in sql:
                key = "day"
        if key:
            async with cursor.connection.cursor() as probe:
                # EXPLAIN ANALYZE executes the write too. Undo only the probe.
                await execute(probe, "SAVEPOINT plan_probe")
                await execute(
                    probe, b"EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) " + sql, *args, **kwargs
                )
                plans[key] = (await probe.fetchone())[0][0]
                await execute(probe, "ROLLBACK TO SAVEPOINT plan_probe")
                await execute(probe, "RELEASE SAVEPOINT plan_probe")
        return await execute(cursor, query, *args, **kwargs)

    async def replace(conn):
        await daily.replace(conn, UUID(rec.source["uid"][:32]))

    with monkeypatch.context() as patch:
        patch.setattr(AsyncCursor, "execute", measure)
        world.run(replace)
        assert on(world, daily.publish)
    for page in (read(client, chosen), read(client, chosen, zone="Asia/Kolkata")):
        # 18:00 UTC on this day still falls before the half-hour midnight.
        assert page["page"]["devices"] == small["devices"]
        assert page["page"]["first"]["device"] == small["first"]["device"]
    assert set(plans) == {"recording", "day"}

    def nodes(plan):
        yield plan
        for child in plan.get("Plans", []):
            yield from nodes(child)

    visits = {}
    for key, result in plans.items():
        visits[key] = sum(
            (1 + node["Actual Rows"] + node.get("Rows Removed by Filter", 0)) * node["Actual Loops"]
            for node in nodes(result["Plan"])
            if node.get("Relation Name") == "event_party"
        )
        print(key, "event_party work", visits[key], "EXPLAIN ms", result["Execution Time"])
    assert all(0 < count < 100 for count in visits.values()), (
        "Day device lookup expanded unrelated event parties"
    )
    assert not any(
        node["Node Type"] == "Aggregate"
        and node["Actual Loops"] > 1
        and any(child.get("Relation Name") == "event_party" for child in nodes(node))
        for result in plans.values()
        for node in nodes(result["Plan"])
    ), "Day device lookup aggregated parties separately for each event"
    assert any(
        node.get("Index Cond")
        and "protocol_id" in node["Index Cond"]
        and "t >=" in node["Index Cond"]
        for node in nodes(plans["day"]["Plan"])
    ), "Day device lookup did not use a protocol/time index"


def test_short_lists_keep_totals_and_hide_message_text(world: World) -> None:
    rec = Recording("many", "EX-A", START, HZ)
    for i in range(80):
        rec.heard(
            "example",
            i,
            channel=i,
            decoded={"text": "private example"},
            parties=[{"role": "device", "scheme": "sensor", "value": f"EX-{i}"}],
        )
    load(world, rec)
    publish(world)
    page = read(world.browser())["page"]
    assert page["counts"]["message"] == 80
    assert page["channels"][0]["total"] == 80
    assert [row["hz"] for row in page["channels"]] == [HZ + i * 12500 for i in range(10)]
    assert page["first"]["device"]["total"] == 80
    assert [row["value"] for row in page["first"]["device"]["items"]] == [
        f"EX-{i}" for i in range(6)
    ]
    assert "private example" not in str(page)


def regroup(world: World) -> None:
    """The hourly grouping after the individual recordings have already committed."""
    replica.refresh(world.pg, "example")
    world.pg.execute("GRANT SELECT ON ALL TABLES IN SCHEMA radio TO example_read,example_edit")


def test_upgrade_revisits_old_call_pages_only(world: World) -> None:
    load(world, calls.recordings()[0])
    load(world, weeks()[0])
    publish(world)
    client = world.browser()
    untouched = read(client)["built"]
    # Recreate the previous derived schema and its stale, standalone call picks.
    world.pg.execute("ALTER TABLE viewer_derived.day_page DROP COLUMN member_stamp")
    world.pg.execute("DELETE FROM viewer_derived.migration WHERE name='0065_day-groups'")
    regroup(world)
    assert client.get("/api/v1/day").json()["error"]["code"] == "not_migrated"
    migrate.migrate(world.settings)
    assert read(client, "2025-07-10")["state"] == "pending"
    assert read(client)["built"] == untouched
    publish(world)
    [talk] = read(client, "2025-07-10")["page"]["conversations"]
    assert talk["calls"] == 3


def test_regroup_after_publication(world: World) -> None:
    # The other day already has its grouping. Both dates are rewritten by the replica.
    talk, copy, night = calls.recordings()
    load(world, night)
    regroup(world)
    for rec in talk, copy:
        load(world, rec)
    calls.transcripts(world.pg, keys(world))
    publish(world)
    client = world.browser()
    date = "2025-07-10"
    before = read(client, date)
    untouched = read(client, "2025-07-11")["built"]
    assert before["page"]["conversations"][0]["seconds"] == 8

    regroup(world)
    # The word lookup reads the new grouping even before the background check.
    waiting = read(client, date, words="lantern")
    assert waiting["state"] == "pending" and waiting["page"] is None
    publish(world)
    after = read(client, date, words="lantern")
    best = after["page"]["conversations"][0]
    assert (best["calls"], best["speakers"], best["seconds"]) == (3, 2, 12)
    assert best["longest"] and best["most"]
    assert after["page"]["matches"][0]["calls"] == best["calls"]
    assert after["built"] != before["built"]
    assert read(client, "2025-07-11")["built"] == untouched

    regroup(world)
    publish(world)
    assert read(client, date)["built"] == after["built"]
    assert read(client, "2025-07-11")["built"] == untouched

    # Same calls, same grouping algorithm, different pause limit.
    world.pg.execute("INSERT INTO radio.conversation_limits VALUES('dmr',1.5)")
    regroup(world)
    publish(world)
    split = read(client, date)["page"]["conversations"]
    assert sorted(row["calls"] for row in split) == [1, 1, 2]
    assert read(client, "2025-07-11")["built"] == untouched


def test_losing_the_last_members_without_a_load(world: World) -> None:
    for rec in calls.recordings()[:2]:
        load(world, rec)
    regroup(world)
    publish(world)
    client = world.browser()
    date = "2025-07-10"
    [talk] = read(client, date)["page"]["conversations"]
    assert talk["calls"] == 3
    # The calls remain, but the last membership and the copy link both disappear.
    world.pg.execute("DELETE FROM radio.conversations")
    publish(world)
    alone = read(client, date)
    assert [row["calls"] for row in alone["page"]["conversations"]] == [1, 1, 1, 1]
    publish(world)
    assert read(client, date)["built"] == alone["built"]
    regroup(world)
    publish(world)
    assert read(client, date)["page"]["conversations"] == [talk]
    remove(world, "talk")
    remove(world, "talk-copy")
    regroup(world)
    publish(world)
    assert read(client, date)["state"] == "absent"


def test_regroup_after_reading_the_calls_while_publishing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Make the empty tables and grant access before the separate writer starts.
    regroup(world)
    load(world, calls.recordings()[0])
    catch_up(world)
    original = daily.conversations

    async def during(conn, date, *, zone):
        assert zone == daily.ZONE
        result = await original(conn, date, zone=zone)
        world.pg.execute("SET lock_timeout='2s'")
        replica.refresh(world.pg, "example")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(daily, "conversations", during)
        assert on(world, daily.publish)
    client = world.browser()
    assert read(client, "2025-07-10")["state"] == "pending"
    publish(world)
    [talk] = read(client, "2025-07-10")["page"]["conversations"]
    assert (talk["calls"], talk["speakers"], talk["seconds"]) == (3, 2, 12)


def test_sound_words_and_protected_calls(world: World) -> None:
    for rec in calls.recordings():
        load(world, rec)
    group(world)
    key = keys(world)
    calls.transcripts(world.pg, key)
    publish(world)
    client = world.browser()
    date = "2025-07-10"
    page = read(client, date)["page"]
    assert len(page["conversations"]) == 2
    talk = page["conversations"][0]
    assert (talk["calls"], talk["speakers"], talk["seconds"]) == (3, 2, 12)
    assert talk["most"] and talk["longest"] and talk["key"] == key["ex-lamp-one.mp3"]
    assert len(read(client, "2025-07-11")["page"]["conversations"]) == 1
    hit = read(client, date, words="Lantern")["page"]
    assert hit["matches"][0]["key"] == key["ex-lamp-three.mp3"]
    assert "lantern" not in str(hit).lower() and ".mp3" not in str(hit)
    assert read(client, date, words="lan")["page"]["matches"] == []
    assert client.get("/api/v1/day", params={"words": "w" * 81}).status_code == 400
    world.pg.execute(
        "UPDATE radio.event SET encrypted=true WHERE event_key=%s", (key["ex-lamp-three.mp3"],)
    )
    # The old transcript is still in the word index. It cannot be used as evidence.
    assert read(client, date, words="lantern")["page"]["matches"] == []


def test_topics_and_size(world: World) -> None:
    for rec in data.recordings():
        load(world, rec)
    picture = Recording("satellite", "EX-S", datetime(2025, 10, 25, 21, tzinfo=UTC), HZ)
    picture.add(
        "messages",
        "hrpt",
        10,
        decoder="packet-hrpt",
        decoder_version="1.0",
        passed=True,
        check="CCSDS Reed-Solomon (255,223)",
        decoded={
            "type": "hrpt",
            "variant": "meteor_hrpt",
            "image": "a2" * 32 + ".png",
            "width": 64,
            "height": 64,
            "frames_in_run": 30,
            "channel": 2,
        },
    )
    load(world, picture)
    publish(world)
    client = world.browser()
    started = perf_counter()
    reply = client.get("/api/v1/day?date=2025-10-26")
    print(
        "Prepared day in ms",
        round((perf_counter() - started) * 1000, 1),
        "bytes",
        len(reply.content),
    )
    page = reply.json()["page"]
    assert page["counts"]["positions"] == 12
    assert [(r["value"], r["reports"]) for r in page["devices"]] == [("EX-S0", 12), ("EX-S1", 12)]
    assert "latitude" not in reply.text and "longitude" not in reply.text
    shots = read(client, "2025-10-25")["page"]["pictures"]
    [shot] = shots
    assert shot["rec"] == picture.source["uid"][:32]
    assert shot["source"] == "meteor_hrpt" and ".png" not in str(shot)
    assert (
        client.get(f"/api/v1/items/{shot['key']}?recording={shot['rec']}").json()["type"] == "HRPT"
    )
