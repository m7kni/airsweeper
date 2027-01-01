"""Check positions and the Search filter against the imported, invented reports."""

import asyncio
import json
import xml.etree.ElementTree as ET
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import numpy as np
from psycopg import AsyncConnection
from starlette.testclient import TestClient

from airsweeper.listen import decode_channel
from airsweeper.listen.bank import RATE
from airsweeper.listen.recordings import Cut
from airsweeper.synth.dmr_data import packet
from airsweeper.viewer import content, position_backfill
from airsweeper.viewer.query import Filter, match, walk
from tests.viewer import data
from tests.viewer.data import position_attribution as owners
from tests.viewer.data import positions as made
from tests.viewer.test_edits import World, world
from tests.viewer.test_refresh import load

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def _get(client: TestClient, path: str, **params: Any) -> dict:
    reply = client.get(f"/api/v1/{path}", params=params)
    assert reply.status_code == 200, reply.text
    return reply.json()


def _pair(point: dict) -> dict[str, str]:
    return {k: point[k] for k in ("key", "recording")}


def test_position_filter_uses_item_visibility() -> None:
    # Compile the shared row condition at the database boundary, without requiring a server.
    conn = AsyncMock(spec=AsyncConnection)
    conn.execute.return_value.__aiter__.return_value = []  # there are no saved names
    compiled = asyncio.run(match.compile(conn, Filter(has=("position",))))
    assert content.ENCRYPTED in compiled.where, "position filter must use the shared item policy"


def test_sparse_positions_avoid_event_windows() -> None:
    # One window of unrelated traffic can consume the entire page budget. Check the
    # access path without needing a large database or depending on the machine speed.
    conn = AsyncMock(spec=AsyncConnection)
    conn.execute.return_value.__aiter__.return_value = []
    compiled = asyncio.run(match.compile(conn, Filter(has=("position",)), marker=1000))
    floor = datetime(2025, 1, 1, tzinfo=UTC)
    sources = asyncio.run(walk.tables(conn, compiled, floor, walk.FIRST))
    assert sources and not any(isinstance(source, walk.Items) for source in sources), (
        "positions must not walk windows of unrelated events"
    )


def test_sparse_first_page_and_backfill(world: World) -> None:
    old, recent, _ = made.recordings()
    load(world, old)
    busy = replace(recent, rows=[])
    for i in range(2000):
        busy.heard(made.MODE, i, decoded={"type": "status"})
    load(world, busy)
    client = world.browser()
    query = {"q": "has:position", "limit": 1}
    # Give the first page one successful database step, independent of elapsed time.
    limit = walk.Clock.limit

    @asynccontextmanager
    async def one_step(clock, conn):
        async with limit(clock, conn):
            yield
        clock.seconds = 0

    with patch.object(walk.Clock, "limit", one_step):
        first = _get(client, "positions", **query)
    assert first["points"], "the first step missed the old reports"
    [latest] = first["points"]
    assert latest["t"].startswith("2025-01-01T00:00:25")
    assert first["after"]
    assert _pair(latest) == _pair(_get(client, "search", **query)["items"][0])

    # Another recording of the same two points arrives after the first page.
    load(world, replace(old, name="map-late"))
    rest = _get(client, "positions", after=first["after"], **query)
    [earlier] = rest["points"]
    assert rest["complete"] and earlier["recording"] == latest["recording"]
    assert earlier["t"].startswith("2025-01-01T00:00:10")
    all_points = _get(client, "positions")["points"]
    assert len(all_points) == 4
    pages = []
    after = {}
    while len(pages) < 4:
        page = _get(client, "positions", **query, **after)
        [point] = page["points"]
        pages.append(_pair(point))
        if page["complete"]:
            break
        after = {"after": page["after"]}
    assert pages == [_pair(p) for p in all_points]
    assert len({p["recording"] for p in pages}) == 2
    scope = {
        "recordings": [latest["recording"]],
        "identities": [{"value": made.A}],
        "encrypted": False,
    }
    selected = _get(client, "positions", filter=json.dumps(scope))
    assert [_pair(p) for p in selected["points"]] == [_pair(latest), _pair(earlier)]
    scope["encrypted"] = True
    assert not _get(client, "positions", filter=json.dumps(scope))["points"]


def test_dense_positions_bound_event_lookups_and_keep_ties(world: World) -> None:
    old, _, _ = made.recordings()
    dense = replace(old, rows=[])
    for i in range(2400):
        dense.add("positions", made.MODE, i, passed=True, check="example", decoded={},
                  longitude=(i % 10) / 1000, latitude=i / 1000)  # fmt: skip
    load(world, dense)
    pg = world.pg
    pg.execute("SET search_path=radio,public")
    # The newest timestamp spans both a database step and several public pages.
    pg.execute("""WITH tied AS (UPDATE position SET t=(SELECT max(t) FROM position)
        WHERE event_id IN (SELECT event_id FROM position ORDER BY t DESC LIMIT 211)
        RETURNING event_id,t)
        UPDATE event SET t=tied.t FROM tied WHERE event.id=tied.event_id""")
    pg.execute("ANALYZE position; ANALYZE event")
    source = walk.Positions(match.Match(Filter(has=("position",)), None))
    sql, params, _ = source.propose(walk.Place(datetime(2025, 1, 2, tzinfo=UTC)))
    plan = pg.execute(
        f"EXPLAIN (ANALYZE, FORMAT JSON) {sql} LIMIT %(_size)s".encode(),
        {**params, "_size": 200},
    ).fetchone()[0][0]["Plan"]

    def visits(node: dict) -> int:
        relation = node.get("Relation Name", "")
        if relation in ("event", "hot_event", "archived_fact") or relation.startswith("frame_"):
            return node["Actual Loops"] * node["Actual Rows"]
        return sum(visits(child) for child in node.get("Plans", []))

    assert 0 < visits(plan) <= 211, "the first step must read only events inside the time boundary"
    expected = [
        row[0]
        for row in pg.execute("SELECT event_key FROM event ORDER BY t DESC,uid DESC LIMIT 250")
    ]
    client = world.browser()
    seen = []
    after = {}
    for _ in range(5):
        page = _get(client, "positions", limit=50, **after)
        seen.extend(p["key"] for p in page["points"])
        after = {"after": page["after"]}
    assert seen == expected


def test_one_report_at_several_tunings_is_one_point(world: World) -> None:
    old, _, _ = made.recordings()
    twice = replace(old, rows=[])

    def heard(second: float, hz: int, snr: float, place: int = 1) -> None:
        twice.add("positions", made.MODE, second, passed=True, check="example", snr_db=snr,
                  decoded={}, frequency_hz=twice.centre + hz, longitude=place / 1000,
                  latitude=place / 1000)  # fmt: skip

    for step in range(60):
        heard(10, step * 20, 30 + (step == 40))  # one report. The clearest is not the first one
    heard(10.8, 0, 10)  # sent again
    heard(10, 5000, 10)  # the next channel
    heard(10, 0, 10, place=2)
    load(world, twice)
    client = world.browser()
    reply = _get(client, "positions", limit=50)
    assert reply["complete"] and reply["empty"] is None
    assert len(reply["points"]) == 4
    best = _get(client, "search", q="has:position snr>=31")["items"]
    assert [_pair(one) for one in best] == [
        _pair(p) for p in reply["points"] if p["key"] == best[0]["key"]
    ]
    # A filter for one tuning still finds it.
    given = {"frequencies": [{"low": twice.centre + 1170, "high": twice.centre + 1190}]}
    assert len(_get(client, "positions", filter=json.dumps(given))["points"]) == 1


def test_position_attribution_and_lrrp_telemetry(world: World) -> None:
    rec = owners.recording()
    other_radio = {**owners.DMR, "value": "EX-Other-Radio"}
    owners.lrrp(rec, 30, [owners.IP, owners.DMR, other_radio], vertical_speed_ms=True)
    owners.lrrp(rec, 40, [owners.IP], vertical_speed_ms="fast", altitude_accuracy_m=-5)
    owners.lrrp(rec, 50, [{**owners.DMR, "role": "receiver"}])
    load(world, rec)
    client = world.browser()
    dmr = _get(client, "positions", q="type:dmr-lrrp")["points"]
    destination, ip, ambiguous, later, earlier = dmr
    assert earlier["station"] and earlier["station"]["value"] == owners.HANDSET, (
        "LRRP radio sender was not attributed over transport IP"
    )
    assert later["station"] == earlier["station"] and later["previous"] == _pair(earlier)
    assert ip["station"]["scheme"] == "ip" and ip["previous"] is None
    assert ambiguous["station"] is None and destination["station"] is None
    assert earlier["vertical_speed_ms"] == -1.5 and earlier["altitude_accuracy_m"] == 4
    assert later["vertical_speed_ms"] == 0 and later["altitude_accuracy_m"] == 0
    assert "vertical_speed_ms" not in ip and "altitude_accuracy_m" not in ip
    assert "vertical_speed_ms" not in ambiguous

    later, earlier = _get(client, "positions", q="type:ysf")["points"]
    assert earlier["station"] and earlier["station"]["value"] == owners.FUSION
    assert earlier["station"]["scheme"] == "callsign"
    assert later["station"] == earlier["station"] and later["previous"] == _pair(earlier)


def test_lrrp_standalone_position_telemetry(world: World) -> None:
    rec = data.Recording("example-lrrp-fields", owners.RECEIVER, owners.START, data.TRUNKED)
    # Invented report: position, altitude, altitude accuracy, then vertical speed.
    body = bytes.fromhex("6a 00010000 00010000 10 40 03 00 70 41 40")
    report = bytes([19, len(body)]) + body
    air = packet(np.random.default_rng(8), 8, confirmed=True, service=(4001, report, False))
    cut = Cut(world.folder / "invented.iq", rec.start, RATE, rec.centre, RATE, "cf32_le", 1, 0,
              None, ())  # fmt: skip
    batch = decode_channel(cut, rec.centre, air, "dmr-data", work=world.folder)
    [fix] = batch.positions
    rec.rows.append(("positions", {**fix, "passed": True, "check": "CRC-32"}))
    # A nested value keeps precedence if another writer put both forms on a row.
    rec.add("positions", "dmr-lrrp", 10, latitude=0, longitude=0, passed=True, check="example",
            vertical_speed_ms=99, altitude_accuracy_m=99,
            decoded={"vertical_speed_ms": 0, "altitude_accuracy_m": 5})  # fmt: skip
    rec.add("positions", "dmr-lrrp", 20, latitude=0, longitude=0, passed=True, check="example",
            vertical_speed_ms=True, altitude_accuracy_m=-2)  # fmt: skip
    rec.add("positions", "dmr-gps", 30, latitude=0, longitude=0, passed=True, check="example",
            vertical_speed_ms=1, altitude_accuracy_m=2)  # fmt: skip
    load(world, rec)
    ((stored,),) = world.pg.execute("""SELECT e.fields FROM radio.position p
        JOIN radio.event e ON e.id=p.event_id WHERE e.fields->>'position_format'='dmr-lrrp'""").fetchall()
    assert "decoded" not in stored
    assert (stored["vertical_speed_ms"], stored["altitude_accuracy_m"]) == (-1.5, 3)

    other, invalid, nested, standalone = _get(world.browser(), "positions")["points"]
    assert (standalone.get("vertical_speed_ms"), standalone.get("altitude_accuracy_m")) == (
        -1.5,
        3,
    ), "standalone LRRP telemetry was not projected"
    assert (nested["vertical_speed_ms"], nested["altitude_accuracy_m"]) == (0, 5)
    for point in (other, invalid):
        assert "vertical_speed_ms" not in point and "altitude_accuracy_m" not in point


def test_lrrp_backfill_dry_run_range_and_idempotence(world: World, capsys) -> None:
    rec = owners.recording()
    owners.lrrp(rec, 30, [owners.DMR, owners.IP, {**owners.DMR, "value": "EX-Other-Radio"}])
    owners.lrrp(rec, 40, [owners.IP, owners.DMR], protected=True)
    load(world, rec)
    pg = world.pg
    first, second, ambiguous, protected = [
        event
        for (event,) in pg.execute(
            "SELECT event_id FROM radio.position WHERE format='dmr-lrrp' ORDER BY t"
        )
    ]
    pg.execute(
        "UPDATE radio.position SET party_id=NULL WHERE event_id=ANY(%s)",
        ([first, second, protected],),
    )
    path = world.folder / "backfill.dsn"
    path.write_text(pg.info.dsn)
    path.chmod(0o600)

    def bounds(first: int, stop: int) -> list[str]:
        return ["--dsn-file", str(path), "--first-event", str(first), "--stop-event", str(stop)]

    args = bounds(second, second + 1)
    client = world.browser()

    def station_links():
        return [p["station"] for p in _get(client, "positions", q="type:dmr-lrrp")["points"]]

    assert position_backfill.main(args) == 0
    assert capsys.readouterr().out.endswith("Would update 1 DMR position/measurement rows.\n")
    assert station_links() == [None, None, None]
    assert position_backfill.main([*args, "--apply"]) == 0
    assert capsys.readouterr().out.endswith("Updated 1 DMR position/measurement rows.\n")
    ambiguous_station, station, earlier_station = station_links()
    assert station["value"] == owners.HANDSET and ambiguous_station is earlier_station is None
    assert pg.execute(
        "SELECT party_id FROM radio.position WHERE event_id=%s", (protected,)
    ).fetchone() == (None,)
    assert position_backfill.main([*args, "--apply"]) == 0
    assert capsys.readouterr().out.endswith("Updated 0 DMR position/measurement rows.\n")
    all_ids = (first, second, ambiguous, protected)
    assert position_backfill.main(bounds(min(all_ids), max(all_ids) + 1)) == 0
    assert capsys.readouterr().out.endswith("Would update 1 DMR position/measurement rows.\n")


def test_lrrp_backfill_plan_starts_from_the_position_range(world: World) -> None:
    load(world, owners.recording())
    pg = world.pg
    first = pg.execute(
        "SELECT min(event_id) FROM radio.position WHERE format='dmr-lrrp'"
    ).fetchone()[0]
    stop = first + 10_000
    pg.execute("UPDATE radio.position SET party_id=NULL WHERE event_id=%s", (first,))
    # Many unrelated frames have IDs inside the requested range, and many other
    # positions are outside it. Neither should drive the event lookups.
    pg.execute("SELECT radio.ensure_telemetry_month('2025-03-01Z'::timestamptz)")
    pg.execute("""WITH seed AS (SELECT * FROM radio.frame LIMIT 1)
        INSERT INTO radio.frame(id,t,freq_hz,uid,recording_id,decoder_id,kind,checked,event_key_bytes,"grant")
        SELECT n+100,CASE WHEN n%2=0 THEN seed.t ELSE '2025-03-01Z'::timestamptz END,
            seed.freq_hz,left(encode(k,'hex'),32)::uuid,seed.recording_id,seed.decoder_id,'frame','passed',k,false
        FROM seed,(SELECT n,sha256(int8send(n)) k FROM generate_series(1,8000) n) numbered""")
    pg.execute("""WITH seed AS (SELECT * FROM radio.frame LIMIT 1),
        other AS (INSERT INTO radio.hot_event(id,t,freq_hz,uid,recording_id,decoder_id,kind,checked,event_key_bytes)
        SELECT n+20000,seed.t,seed.freq_hz,left(encode(k,'hex'),32)::uuid,seed.recording_id,seed.decoder_id,'message','passed',k
        FROM seed,(SELECT n,sha256(int8send(n)) k FROM generate_series(1,12000) n) numbered RETURNING id,t)
        INSERT INTO radio.position(event_id,t,geog,format)
        SELECT other.id,other.t,o.geog,'dmr-lrrp' FROM other CROSS JOIN
            (SELECT geog FROM radio.position LIMIT 1) o""")
    pg.execute("ANALYZE radio.position; ANALYZE radio.frame; ANALYZE radio.hot_event")

    plans = []
    execute = pg.execute

    def explain(query, params=None, **kwargs):
        if params is not None:
            # EXPLAIN ANALYZE runs the write too; roll that execution back before
            # letting the real command continue under its ordinary transaction.
            with pg.transaction(force_rollback=True):
                plans.append(
                    execute("EXPLAIN (ANALYZE, FORMAT JSON) " + query, params).fetchone()[0][0][
                        "Plan"
                    ]
                )
        return execute(query, params, **kwargs)

    with patch.object(pg, "execute", explain):
        assert position_backfill.repair(pg, first, stop) == 1
        assert position_backfill.repair(pg, first, stop, apply=True) == 1
    assert len(plans) == 2

    def nodes(node):
        yield node
        for child in node.get("Plans", ()):
            yield from nodes(child)

    for plan in plans:
        scans = [n for n in nodes(plan) if n.get("Actual Loops") and n.get("Relation Name")]
        frames = [n for n in scans if n["Relation Name"].startswith("frame_")]
        assert frames and {n["Relation Name"] for n in frames} == {"frame_202504"}, (
            "backfill searched a frame month with no eligible position"
        )
        assert sum(n["Actual Loops"] for n in frames) == 1, (
            "backfill looked up frames before filtering eligible positions"
        )
        assert any(n.get("Index Cond") and n["Relation Name"] == "position" for n in scans), (
            "backfill did not use the position event ID index"
        )


def test_position_downloads(world: World) -> None:
    for rec in made.recordings():
        load(world, rec)
    made.mark_ineligible(world.pg)
    world.pg.execute("""UPDATE radio.event SET fields=fields||'{"accuracy_m":23}',snr_db=17
        WHERE id IN (SELECT event_id FROM radio.position WHERE course_deg=0)""")
    client = world.browser()
    page = _get(client, "positions", filter=json.dumps({"to": made.END}), q=f"type:{made.MODE}")
    last, first = page["points"][0], page["points"][-1]
    assert first["accuracy_m"] == 23 and first["snr_db"] == 17
    assert first["receiver"] == made.RECEIVER and last["accuracy_m"] is None
    selected = {"items": [_pair(last), _pair(first)]}
    for kind in ("geojson", "kml", "gpx"):
        response = client.post(f"/api/v1/positions.{kind}", json=selected)
        assert response.status_code == 200, response.text
        assert made.RECEIVER not in response.text and made.A not in response.text
        assert response.headers["content-disposition"].endswith(f'"positions.{kind}"')
        if kind == "geojson":
            collection = response.json()
            assert collection["type"] == "FeatureCollection"
            a, b = collection["features"]
            assert a["geometry"] == {"type": "Point", "coordinates": [7 / 1000, 3 / 1000]}
            assert b["geometry"]["coordinates"] == [2 / 1000, 2 / 1000, 0]
            assert b["properties"]["t"] == first["t"]
        elif kind == "kml":
            root = ET.fromstring(response.content)
            assert root.tag == "{http://www.opengis.net/kml/2.2}kml"
            nodes = root.findall(".//{*}Point/{*}coordinates")
            assert [list(map(float, (n.text or "").split(","))) for n in nodes] == [
                [7 / 1000, 3 / 1000],
                [2 / 1000, 2 / 1000, 0],
            ]
        else:
            root = ET.fromstring(response.content)
            assert root.tag == "{http://www.topografix.com/GPX/1/1}gpx"
            one, two = root.findall("{*}wpt")
            assert (float(one.attrib["lat"]), float(one.attrib["lon"])) == (3 / 1000, 7 / 1000)
            assert one.find("{*}ele") is None and float(two.findtext("{*}ele") or "nan") == 0
            assert two.findtext("{*}time") == first["t"]
    world.pg.execute("UPDATE radio.event SET encrypted=true WHERE event_key=%s", (first["key"],))
    assert client.post("/api/v1/positions.gpx", json=selected).status_code == 409
    assert client.post("/api/v1/positions.gpx", json={"items": []}).status_code == 400


def test_position_filter_and_trails(world: World) -> None:
    for rec in made.recordings():
        load(world, rec)
    excluded = made.mark_ineligible(world.pg)
    client = world.browser()
    filt = {"from": made.START, "to": made.END, "receivers": [made.RECEIVER]}
    query = {"filter": json.dumps(filt), "q": f"type:{made.MODE} has:position"}
    reply = _get(client, "positions", **query)
    points = reply["points"]
    assert reply["complete"] and reply["after"] is None
    searched = _get(client, "search", **query)
    assert reply["read"] == searched["read"]
    items = searched["items"]
    eligible = excluded.isdisjoint(p["key"] for p in [*points, *items])
    assert eligible, "position results include ineligible reports"
    assert [_pair(p) for p in points] == [_pair(i) for i in items]
    assert _get(client, "search/count", **query)["count"] == 7
    assert _get(client, "search/count", **query, routine="yes")["count"] == 0
    ambiguous, destination, b2, b1, a3, a2, a1 = points
    assert all(p["report"] == "Handset location" for p in points)
    for p in (ambiguous, destination):
        assert p["station"] is None and p["previous"] is None and not p["gap"]
    assert [p["station"]["id"] for p in (b1, b2, a1, a2, a3)] == [
        f"dmr-radio::{who}" for who in (made.B, made.B, made.A, made.A, made.A)
    ]
    assert b1["previous"] is None and b2["previous"] == _pair(b1)
    assert a1["previous"] is None and a2["previous"] == _pair(a1)
    assert a3["previous"] is None and a3["gap"]
    assert not any(p["gap"] for p in (a1, a2, b1, b2))
    assert reply["gap_seconds"] == 6 * 3600
    assert [a1[k] for k in ("altitude_m", "speed_kmh", "course_deg")] == [0, 0, 0]
    assert [a2[k] for k in ("altitude_m", "speed_kmh", "course_deg")] == [None, None, None]
    assert (a3["type"], a3["format"], a3["freq_hz"]) == (made.MODE, made.MODE, data.TRUNKED)
    assert set(a3) == {
        "key",
        "recording",
        "t",
        "latitude",
        "longitude",
        "altitude_m",
        "speed_kmh",
        "course_deg",
        "receiver",
        "type",
        "format",
        "freq_hz",
        "snr_db",
        "accuracy_m",
        "cell_minutes",
        "station",
        "report",
        "previous",
        "gap",
    }
    _get(client, f"items/{a3['key']}", recording=a3["recording"])

    # The map-only route adds the same condition even without the explicit search filter.
    other = _get(client, "positions", filter=json.dumps(filt))["points"]
    [text] = [p for p in other if p["report"] == "Text with position"]
    assert "text" not in text and len(other) == len(points) + 1
    assert text["cell_minutes"] == 0.01
    world.pg.execute(
        """UPDATE radio.event SET fields=fields||'{"decoded":{"ambiguity":2}}'
        WHERE event_key=%s""",
        (text["key"],),
    )
    [coarse] = _get(client, "positions", q="type:aprs", filter=json.dumps(filt))["points"]
    assert coarse["cell_minutes"] == 1
    # A page boundary never manufactures a link to a point that is not on this page.
    first = _get(client, "positions", **query, limit=5)
    rest = _get(client, "positions", **query, after=first["after"], limit=5)
    assert [_pair(p) for p in first["points"] + rest["points"]] == [_pair(p) for p in points]
    assert rest["complete"] and not first["points"][-1]["gap"]
