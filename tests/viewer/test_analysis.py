"""Invented periods through Analysis and Search, using the real reception worker."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from time import perf_counter
from uuid import UUID

import pytest
from starlette.testclient import TestClient

from airsweeper.viewer.refresh.receptions import rebuild
from tests.viewer.data import Recording, calls
from tests.viewer.data.unusual import START, weeks
from tests.viewer.test_calls import group
from tests.viewer.test_edits import World, world
from tests.viewer.test_receptions import _choose, _read, catch_up, load

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]

CHANNEL = 150_000_000


def analyse(client: TestClient, filters: dict, zone: str = "Europe/London") -> dict:
    response = client.get("/api/v1/analysis", params={"filter": json.dumps(filters), "zone": zone})
    assert response.status_code == 200, response.text
    return response.json()


def search(client: TestClient, filters: dict, cell: dict) -> list[dict]:
    given = {**filters, "from": cell["from"], "to": cell["to"]}
    if cell["hz"] is not None:
        given["frequencies"] = [{"hz": cell["hz"]}]
    result = client.get("/api/v1/search", params={"filter": json.dumps(given)}).json()
    assert result["after"] is None
    assert len(result["items"]) == cell["receptions"]
    return result["items"]


def test_midnight_fold_overlap_and_choices(world: World) -> None:
    start = datetime(2025, 10, 25, 22, 30, tzinfo=UTC)
    first = Recording("first", "EX-A", start, CHANNEL)
    other = Recording("other", "EX-B", start + timedelta(minutes=15), CHANNEL)
    for rec in (first, other):
        offset = (rec.start - start).total_seconds()
        rec.heard("dmr", 1800 - offset, decoded={"text": "matching words"})
        load(world, rec)
    # The same public key may exist in both recordings, even at exactly midnight.
    world.pg.execute("""UPDATE radio.event e SET uid=v.uid,event_key_bytes=v.event_key_bytes
        FROM radio.event v WHERE e.id>v.id""")
    repeated = Recording("later", "EX-A", start + timedelta(minutes=90), CHANNEL, minutes=60)
    repeated.heard("dmr", 1, decoded={"text": "first hour"})
    load(world, repeated)
    later = Recording("later-again", "EX-A", start + timedelta(minutes=150), CHANNEL, minutes=30)
    later.heard("dmr", 1, decoded={"text": "second hour"})
    load(world, later)
    catch_up(world)
    client = world.browser()
    filters = {
        "from": "2025-10-25T22:30Z",
        "to": "2025-10-26T03:00Z",
        "frequencies": [{"hz": CHANNEL}],
    }
    result = analyse(client, filters)
    assert [r["receptions"] for r in result["days"]] == [0, 4]
    assert [r["receptions"] for r in analyse(client, filters, "UTC")["days"]] == [2, 2]
    quiet, pair, early, late, missing = result["hours"]
    assert quiet["covered_seconds"] == 1800 and quiet["receptions_per_hour"] == 0
    assert missing["covered_seconds"] == 0 and missing["receptions_per_hour"] is None
    assert (
        pair["covered_seconds"] == 2700 and pair["receptions"] == 2 and pair["transmissions"] == 1
    )
    assert late["transmissions_per_hour"] == 2
    assert [row["from"] for row in (early, late)] == [
        "2025-10-26T00:00:00.000000Z",
        "2025-10-26T01:00:00.000000Z",
    ]
    for cell, rec in ((early, repeated), (late, later)):
        [found] = search(client, filters, cell)
        assert found["recording"] == rec.source["uid"][:32]
    refs = search(client, filters, pair)
    assert refs[0]["key"] == refs[1]["key"]
    assert {row["recording"] for row in refs} == {rec.source["uid"][:32] for rec in (first, other)}
    copies = _read(client, refs[0])["items"]
    _choose(client, copies, {"key": refs[0]["key"], "recording": refs[0]["recording"]})
    just_one = analyse(client, filters | {"recordings": [refs[1]["recording"]]})["hours"][1]
    assert just_one["transmissions"] == 1
    assert analyse(client, filters | {"receivers": ["EX-A"]})["hours"][1]["covered_seconds"] == 1800
    _choose(client, copies, "separate")
    assert analyse(client, filters)["hours"][1]["transmissions_per_hour"] == 2 * 3600 / 2700


def test_signal_on_edge_and_spring_clock_change(world: World) -> None:
    rec = Recording("jump", "EX-A", datetime(2025, 3, 30, 0, 30, tzinfo=UTC), CHANNEL)
    rec.add(
        "observations",
        "unknown",
        1800,
        width_hz=9000,
        duration_s=1,
        level_db=-70,
        snr_db=32,
        modulation="fsk",
    )
    load(world, rec)
    catch_up(world)
    client = world.browser()
    assert client.get("/api/v1/analysis/choices").json()["receivers"] == ["EX-A"]
    filters = {
        "from": "2025-03-30T00:00Z",
        "to": "2025-03-30T03:00+01:00",
        "receivers": ["EX-A"],
        "kinds": ["signal"],
        "snr_db": {"low": 30},
        "modulations": ["fsk"],
    }
    below = filters | {"frequencies": [{"low": CHANNEL - 100, "high": CHANNEL}]}
    above = filters | {"frequencies": [{"low": CHANNEL, "high": CHANNEL + 100}]}
    assert analyse(client, below)["total"]["receptions"] == 0
    result = analyse(client, above)
    first, third = result["hours"]
    assert first["receptions"] == 0 and third["receptions"] == 1
    [(key,)] = world.pg.execute("SELECT event_key FROM radio.event").fetchall()
    for cell in (third, result["channels"][0], result["days"][0]):
        [item] = search(client, above, cell)
        assert (item["key"], item["recording"]) == (key, rec.source["uid"][:32])


def test_dense_frames_are_not_a_partial_chart(world: World) -> None:
    rec = Recording("control", "EX-A", datetime(2025, 5, 2, 18, tzinfo=UTC), CHANNEL)
    rec.heard("dmr", 30, decoded={"text": "invented"})
    load(world, rec)
    catch_up(world)
    world.pg.execute("""INSERT INTO radio.event(t,freq_hz,uid,event_key_bytes,recording_id,decoder_id,protocol_id,kind,checked)
        SELECT e.t + i * interval '1 ms',freq_hz,md5(i::text)::uuid,decode(repeat(md5(i::text),2),'hex'),
        recording_id,decoder_id,protocol_id,'frame','none' FROM radio.event e CROSS JOIN generate_series(1,100000) i""")
    world.pg.execute("ANALYZE radio.hot_event,radio.frame,radio.archived_fact")
    client = world.browser()
    filters = {"from": "2025-05-02T18:00Z", "to": "2025-05-02T19:00Z"}
    assert analyse(client, filters)["total"]["transmissions"] == 1
    busy = analyse(client, filters | {"routine": True})
    assert not busy["complete"] and "hours" not in busy
    short = analyse(client, filters | {"routine": True, "to": "2025-05-02T18:00:31Z"})["total"]
    assert (short["receptions"], short["frames"], short["transmissions"]) == (1000, 999, 1)


def test_defaults_use_recent_recorded_spans_in_scope(world: World) -> None:
    start = datetime(2026, 6, 1, 10, tzinfo=UTC)
    for day, receiver, hz, minutes in (
        (1, "EX-A", CHANNEL, 60),
        (5, "EX-A", CHANNEL, 30),
        (7, "EX-A", CHANNEL + 10_000_000, 60),
        (11, "EX-B", CHANNEL, 60),
    ):
        rec = Recording(f"example-{day}", receiver, start.replace(day=day), hz, minutes)
        rec.heard("dmr", 1, decoded={"text": "example"})
        load(world, rec)
    client = world.browser()
    response = client.get("/api/v1/analysis/choices", params={"q": "receiver:EX-A freq:150.0MHz"})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["receivers"] == ["EX-A", "EX-B"]
    assert [(p["from"][:16], p["to"][:16]) for p in data["periods"]] == [
        ("2026-06-05T10:00", "2026-06-05T10:30"),
        ("2026-06-01T10:00", "2026-06-01T11:00"),
    ]


def test_alignment_distinguishes_quiet_channels_from_out_of_scope(world: World) -> None:
    rec = Recording("alignment", "EX-A", START, CHANNEL)
    rec.heard("dmr", 1, decoded={"text": "example"})
    load(world, rec)
    catch_up(world)
    client = world.browser()
    params = {
        "filter": json.dumps(
            {
                "from": START.isoformat(),
                "to": (START + timedelta(hours=1)).isoformat(),
                "frequencies": [{"low": CHANNEL, "high": CHANNEL + 20000}],
            }
        )
    }
    response = client.get(
        "/api/v1/analysis",
        params=[
            *params.items(),
            ("channel", CHANNEL + 12500),
            ("channel", CHANNEL - 12500),
        ],
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert [cell["hz"] for cell in data["channels"]] == [CHANNEL]
    quiet, outside = data["comparison_channels"]
    assert (quiet["hz"], quiet["covered_seconds"], quiet["transmissions_per_hour"]) == (
        CHANNEL + 12500,
        3600,
        0,
    )
    assert (outside["hz"], outside["covered_seconds"], outside["transmissions_per_hour"]) == (
        CHANNEL - 12500,
        0,
        None,
    )
    assert client.get("/api/v1/analysis", params=params | {"channel": "1e3"}).status_code == 400


@pytest.mark.parametrize("endpoint", ["analysis", "unusual"])
def test_dense_unknown_signals_do_not_hide_calls_and_messages(world: World, endpoint: str) -> None:
    now, *earlier = weeks()
    now.add("calls", "dmr", **calls.lamp(80, "invented-call", source="EX-1"))
    for rec in (now, *earlier):
        load(world, rec)
    catch_up(world)
    world.pg.execute("""INSERT INTO radio.event(t,freq_hz,uid,event_key_bytes,recording_id,decoder_id,protocol_id,kind,checked)
        SELECT t+i*interval '1 ms',freq_hz,md5('unknown'||i)::uuid,decode(repeat(md5('unknown'||i),2),'hex'),
            recording_id,decoder_id,protocol_id,'signal','none'
        FROM (SELECT * FROM radio.event WHERE t='2026-04-11T18:00:10Z' LIMIT 1) seed
        CROSS JOIN generate_series(1,25001) i""")
    world.pg.execute("ANALYZE radio.hot_event,radio.archived_fact")
    client = world.browser()
    filters = {"from": START.isoformat(), "to": (START + timedelta(hours=2)).isoformat()}
    if endpoint == "analysis":
        data = analyse(client, filters)
    else:
        response = client.get("/api/v1/unusual?date=2026-04-11")
        assert response.status_code == 200, response.text
        data = response.json()
    assert data["complete"], f"{endpoint} refused a period crowded only by unknown signals"
    if endpoint == "analysis":
        assert data["total"]["receptions"] == 23
        items = search(client, filters | {"kinds": ["call", "message"]}, data["total"])
        assert {item["kind"] for item in items} == {"call", "message"}
        assert not analyse(client, filters | {"kinds": ["signal"]})["complete"]
    else:
        [row] = [row for row in data["channels"] if row["hz"] == CHANNEL]
        assert row["samples"][0]["receptions"] == 9


def test_busy_evening(world: World) -> None:
    first = Recording("busy", "EX-A", calls.SIX, CHANNEL, minutes=360)
    second = Recording("other-radio", "EX-B", calls.SIX, CHANNEL)
    overlap = Recording("same-radio", "EX-A", calls.SIX, CHANNEL)
    for rec, second_at in ((first, 50), (second, 50.05)):
        rec.add("calls", "dmr", **calls.lamp(second_at, rec.name, source="EX-302"))
    first.add("calls", "dmr", **calls.lamp(61, "next", source="EX-301"))
    for rec in first, overlap:
        rec.heard("dmr", 300, decoded={"text": "same recording window"})
    for rec in first, second, overlap:
        load(world, rec)
    group(world)
    assert world.pg.execute(
        "SELECT count(*) FROM radio.conversation_members WHERE copy_of IS NOT NULL"
    ).fetchone() == (1,)
    catch_up(world)
    # Six hours, each with 2,800 messages, 400 calls and 12,800 control frames.
    # Give every message distinct evidence so the reception index is busy too.
    uid = UUID(hex=first.source["uid"][:32])
    world.pg.execute(
        """INSERT INTO radio.event(t,freq_hz,uid,event_key_bytes,recording_id,decoder_id,protocol_id,kind,checked,seconds,raw)
        SELECT start + i * interval '225 ms',e.freq_hz+12500,md5(i::text)::uuid,decode(repeat(md5(i::text),2),'hex'),
        recording_id,decoder_id,protocol_id,(CASE WHEN i%%40=0 THEN 'call' WHEN i%%5=0 THEN 'message' ELSE 'frame' END)::radio.event_kind,
        'none',CASE WHEN i%%40=0 THEN 3 END,uuid_send(md5(i::text)::uuid)
        FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id CROSS JOIN generate_series(0,95999) i
        WHERE r.uid=%s AND e.kind='message'""",
        (uid,),
    )
    world.pg.execute("ANALYZE radio.hot_event,radio.frame,radio.archived_fact")
    world.run(lambda conn: rebuild(conn, uid))
    world.pg.execute("ANALYZE viewer_derived.reception")
    client = world.browser()
    filters = {"from": calls.SIX.isoformat(), "to": calls.MIDNIGHT.isoformat()}
    started = perf_counter()
    result = analyse(client, filters)
    print("Busy evening analysis (ms):", round(1000 * (perf_counter() - started)))
    assert result["complete"], "ordinary evening refused"
    assert [hour["receptions"] for hour in result["hours"]] == [3205, 3200, 3200, 3200, 3200, 3200]
    assert result["total"]["transmissions"] == 19203
    assert result["total"]["covered_seconds"] == 21600
    assert [ch["receptions"] for ch in result["channels"]] == [19200, 5]
    assert len(search(client, filters, result["channels"][1])) == 5
    gap = result["gaps"][0]
    assert gap["hz"] == CHANNEL and gap["seconds"] == 6.95
    matches = search(client, filters | {"kinds": ["call"]}, gap | {"receptions": 3})
    assert len({row["recording"] for row in matches}) == 2
    bad = client.get(
        "/api/v1/analysis", params={"filter": json.dumps(filters), "zone": "Example/Missing"}
    )
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "bad_zone"
