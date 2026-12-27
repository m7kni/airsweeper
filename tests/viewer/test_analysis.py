"""Invented periods through Analysis and Search, using the real reception worker."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from starlette.testclient import TestClient

from tests.viewer.data import Recording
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
    world.pg.execute("""UPDATE radio.event e SET uid=v.uid,event_key=v.event_key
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
    world.pg.execute("""INSERT INTO radio.event(t,freq_hz,uid,event_key,recording_id,decoder_id,protocol_id,kind,checked)
        SELECT e.t + i * interval '1 ms',freq_hz,md5(i::text)::uuid,repeat(md5(i::text),2),
        recording_id,decoder_id,protocol_id,'frame','none' FROM radio.event e CROSS JOIN generate_series(1,100000) i""")
    world.pg.execute("ANALYZE radio.event")
    client = world.browser()
    filters = {"from": "2025-05-02T18:00Z", "to": "2025-05-02T19:00Z"}
    assert analyse(client, filters)["total"]["transmissions"] == 1
    busy = analyse(client, filters | {"routine": True})
    assert not busy["complete"] and "hours" not in busy
    short = analyse(client, filters | {"routine": True, "to": "2025-05-02T18:00:31Z"})["total"]
    assert (short["receptions"], short["frames"], short["transmissions"]) == (1000, 999, 1)
