"""Five synthetic Saturdays through the viewer, with real imports and copy choices."""

from datetime import UTC, datetime, timedelta
from time import perf_counter

from starlette.testclient import TestClient

from tests.viewer.data import Recording
from tests.viewer.data.unusual import HZ, START, weeks
from tests.viewer.test_edits import World, change, world
from tests.viewer.test_receptions import _choose, _read, catch_up, load

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def compare(client: TestClient) -> dict:
    reply = client.get("/api/v1/unusual?date=2026-04-11")
    assert reply.status_code == 200, reply.text
    return reply.json()


def test_pending_comparison_reports_existing_evenings(world: World) -> None:
    now, earlier, *_ = weeks()
    load(world, now)
    # A queued import says nothing about which of the four earlier dates exist.
    catch_up(world)
    world.pg.execute("INSERT INTO radio.harvest_plan(plan) VALUES('example')")
    world.pg.execute("""INSERT INTO radio.harvest_job(plan,ordinal,cost,memory_mib,threads,state)
        VALUES('example',1,1,1,1,'ready')""")
    client = world.browser()
    empty = compare(client)
    assert empty["loading"] and not empty["complete"]
    assert "0 of 4" in empty["message"]
    # Two overlapping recordings on the same evening still supply only one date.
    load(world, earlier)
    overlap = Recording("overlap", "EX-B", earlier.start, HZ, 30)
    overlap.heard("dmr", 1, decoded={"text": "example"})
    load(world, overlap)
    pending = compare(client)
    assert not pending["complete"] and "1 of 4" in pending["message"]
    missing = client.get("/api/v1/unusual?date=2026-04-12").json()
    assert not missing["complete"] and "no recording" in missing["message"].lower()


def test_unequal_hours_and_late_import(world: World) -> None:
    for rec in weeks():
        load(world, rec)
    catch_up(world)
    client = world.browser()
    data = compare(client)
    assert [r["from"][:13] for r in data["periods"]] == [
        "2026-04-11T17",
        "2026-04-04T17",
        "2026-03-28T18",
        "2026-03-21T18",
        "2026-03-14T18",
    ]
    assert [r["seconds"] for r in data["periods"]] == [7200, 1800, 3600, 5400, 3600]
    assert [(r["hz"], r["increase"]) for r in data["channels"]] == [
        (HZ, 3),
        (HZ + 25000, 3),
        (HZ + 37500, 1),
    ]
    assert [(r["identity"]["value"], r["increase"]) for r in data["busier"]] == [
        ("EX-1", 3),
        ("EX-4", 1),
    ]
    assert [r["identity"]["value"] for r in data["new"]] == ["EX-3"]
    late = Recording("late", "EX-B", START - timedelta(weeks=1), HZ, 30)
    for i in range(12):
        late.heard("dmr", i, channel=2, decoded={"text": f"earlier {i}", "source": "EX-3"})
    load(world, late)
    assert not compare(client)["complete"]
    catch_up(world)
    refreshed = compare(client)
    assert refreshed["new"] == []
    assert [r["hz"] for r in refreshed["channels"]] == [HZ, HZ + 37500]
    assert [r["identity"]["value"] for r in refreshed["busier"]] == ["EX-1", "EX-4"]
    assert client.get("/api/v1/unusual?date=not-a-date").status_code == 400
    assert client.get("/api/v1/unusual?date=2026-04-11&zone=Unknown/Zone").status_code == 400


def test_custom_overnight_window_includes_quiet_named_identity(world: World) -> None:
    current, *earlier = weeks()
    for rec in earlier:
        rec.heard("dmr", 6, channel=4, decoded={"text": "invented baseline", "source": "EX-QUIET"})
    for rec in (current, *earlier):
        load(world, rec)
    catch_up(world)
    client = world.browser()
    change(client, "name", "Example quiet radio", subject="dmr-radio::EX-QUIET")
    response = client.get("/api/v1/unusual?date=2026-04-11&start=17:30&end=00:30")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["complete"]
    assert data["periods"][0]["from"].startswith("2026-04-11T16:30:")
    assert data["periods"][0]["to"].startswith("2026-04-11T23:30:")
    assert data["busier"][0]["identity"]["value"] == "EX-1"
    [channel] = data["quieter_channels"]
    assert (channel["hz"], channel["increase"]) == (HZ + 50000, -1)
    [quiet] = data["quieter_identities"]
    assert quiet["identity"]["id"] == "dmr-radio::EX-QUIET"
    assert quiet["identity"]["name"] == "Example quiet radio"
    assert quiet["increase"] == -1
    assert [s["transmissions"] for s in quiet["samples"]] == [0, 1, 1, 1, 1]
    assert quiet["samples"][0]["seconds"] == 7200
    for query in ("start=24:00", "end=00", "start=00:00", "end=18:00"):
        assert client.get(f"/api/v1/unusual?date=2026-04-11&{query}").status_code == 400


def test_spring_clock_gap_is_not_recorded_time(world: World) -> None:
    # A recording crosses the collapsed window's UTC instant and a message
    # lands exactly on it. Neither counts towards recorded time or activity.
    for channel, dates in enumerate(((5, 29, 22, 15), (5, 29, 22))):
        for day in dates:
            start = (
                datetime(2026, 4, day, 0, 30, tzinfo=UTC)
                if day == 5
                else datetime(
                    2026,
                    3,
                    day,
                    1,
                    15 if day == 29 else 30,
                    tzinfo=UTC,
                )
            )
            rec = Recording(
                f"clock-{channel}-{day}",
                "EX-A",
                start,
                HZ + 20_000_000 * channel,
                minutes=60 if day == 29 else 30,
            )
            rec.heard(
                "dmr",
                900 if day == 29 else 1,
                channel=1 if day == 5 else 0,
                decoded={
                    "text": "example clock",
                    "source": "EX-PRESENT" if day == 5 else f"EX-{channel}",
                },
            )
            load(world, rec)
    catch_up(world)
    client = world.browser()
    response = client.get("/api/v1/unusual?date=2026-04-05&start=01:30&end=02:00")
    assert response.status_code == 200, (
        f"clock-jump comparison should return coverage: {response.text}"
    )
    data = response.json()
    assert data["complete"]
    assert [p["seconds"] for p in data["periods"]] == [1800, 0, 1800, 1800, 0]
    [channel] = data["quieter_channels"]
    [identity] = data["quieter_identities"]
    assert channel["hz"] == HZ and identity["identity"]["value"] == "EX-0"
    for row in (channel, identity):
        assert row["increase"] == -2
        assert row["samples"][1] == {"receptions": 0, "transmissions": 0, "seconds": 0}


def test_copies_and_too_little_history(world: World) -> None:
    now, earlier, other, *_ = weeks()
    copy = Recording("overlap", "EX-B", START, HZ, 120)
    copy.heard("dmr", 110, channel=1, decoded={"text": "example 1 0", "source": "EX-2"})
    for rec in now, earlier, copy:
        load(world, rec)
    catch_up(world)
    client = world.browser()
    sparse = compare(client)
    assert sparse["omitted"] and not any(sparse["totals"].values())
    # Two evenly covered hours in total before; count four earlier transmissions.
    other.minutes = 90
    other.heard("dmr", 112, channel=1, decoded={"text": "extra", "source": "EX-2"})
    load(world, other)
    catch_up(world)
    assert HZ + 12500 not in [r["hz"] for r in compare(client)["channels"]]
    key, uid = world.pg.execute(
        """SELECT event_key,r.uid FROM radio.event e JOIN radio.recording r ON e.recording_id=r.id WHERE r.radio='EX-B' """
    ).fetchone()
    pair = _read(client, {"recording": uid.hex, "key": key})["items"]
    _choose(client, pair, "separate")
    [row] = [r for r in compare(client)["channels"] if r["hz"] == HZ + 12500]
    assert row["samples"][0] == {"transmissions": 5, "receptions": 5, "seconds": 7200}
    assert row["increase"] == 0.5


def test_busy_weeks(world: World) -> None:
    for rec in weeks(full=True):
        load(world, rec)
    # 19,200 ordinary events per evening alongside 76,800 control frames.
    world.pg.execute("""INSERT INTO radio.event(t,freq_hz,uid,event_key_bytes,recording_id,decoder_id,protocol_id,kind,checked,raw)
        SELECT start + i * interval '225 ms',freq_hz,md5(i::text)::uuid,decode(repeat(md5(i::text),2),'hex'),recording_id,decoder_id,protocol_id,
        (CASE WHEN i%5=0 THEN 'message' ELSE 'frame' END)::radio.event_kind,'none',uuid_send(md5(i::text)::uuid)
        FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id CROSS JOIN generate_series(0,95999) i
        WHERE e.t=start+interval '10 seconds' """)
    world.pg.execute("ANALYZE radio.hot_event,radio.frame,radio.archived_fact")
    catch_up(world)
    world.pg.execute("ANALYZE viewer_derived.reception")
    started = perf_counter()
    data = compare(world.browser())
    print("Busy weeks (ms):", round(1000 * (perf_counter() - started)))
    assert data["complete"]
    assert [s["transmissions"] for s in data["channels"][0]["samples"]] == [
        19208,
        19201,
        19201,
        19201,
        19201,
    ]
