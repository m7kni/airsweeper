"""A historical scan and an independent event at the same frequency, over HTTP."""

from time import perf_counter

import pytest
from jsonschema import Draft202012Validator
from jsonschema.protocols import Validator

from tests.viewer.data.sweep import PAGER, SNAPSHOT, fill
from tests.viewer.test_edits import World, world

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]
BASE = f"/api/v1/sweep/{SNAPSHOT}"


def test_recordings_without_a_sweep(world: World) -> None:
    world.load("present", ("first", 1), ("next", 2))
    client = world.browser()
    response = client.get("/api/v1/sweep")
    assert response.status_code == 200, response.text
    assert response.json()["snapshot"] is None
    saved = client.get("/api/v1/sweep/snapshots").raise_for_status().json()
    assert saved == {"snapshots": [], "after": None, "next": None}
    data = client.get("/api/v1/sweep/events?hz=100000").json()
    assert [(e["checked"], e["t"][17:19]) for e in data["events"]] == [
        ("passed", "02"),
        ("passed", "01"),
    ]
    assert client.get("/api/v1/sweep/events?hz=100001").json()["events"] == []


def test_scans_checks_visits_and_gaps(world: World) -> None:
    fill(world.pg)
    client = world.browser()
    summary = client.get("/api/v1/sweep").json()
    assert summary["cells"][0]["trace"][64] == 19
    assert summary["cells"][1]["trace"] == [None] * 128

    def results(**filters: str) -> list:
        reply = client.get(f"{BASE}/signals", params=filters)
        assert reply.status_code == 200, reply.text
        return [s["type"] for s in reply.json()["signals"]]

    assert results() == ["EX pager", "EX mesh"]
    assert results(scan="compare", sort="-last") == ["EX pager", "EX mesh", "EX pager repeat"]
    assert results(sort="difference") == ["EX pager", "EX mesh"]
    assert results(scan="sensitive", sort="first") == ["EX pager repeat", "EX mesh"]
    assert results(scan="new", kind="mesh", checked="failed") == ["EX mesh"]
    assert results(scan="main", radio="several", q="LOCK") == ["EX pager"]
    assert results(checked="missing") == ["EX pager"]
    assert results(radio="only:EX-A") == []
    assert results(radio="only:EX-C") == ["EX mesh"]
    assert results(confidence="unknown") == ["Unidentified"]
    assert results(low="150000000", high="150025000") == ["EX pager"]
    assert results(q="%") == []
    for bad in ("sort=invalid", "a=EX-C&b=EX-C", "low=-2", "offset=1.2", "scan=missing"):
        assert client.get(f"{BASE}/signals?{bad}").status_code == 400
    detail = client.get(f"{BASE}/signals/{PAGER}").json()
    assert detail["signal"]["checked"] is None
    assert detail["signal"]["confidence"] == "decoded"
    assert detail["signal"]["heard"] == 2 and detail["signal"]["covered"] == 3
    assert [(v["radio"], v["level_db"]) for v in detail["visits"]] == [("EX-A", 19), ("EX-B", 11)]
    assert [row["type"] for row in detail["neighbours"]] == ["EX pager repeat", "EX mesh"]
    assert [r["finds"] for r in client.get(f"{BASE}/growth").json()["growth"]] == [2, 3]
    assert (
        client.get(f"{BASE}/compare?a=EX-B&b=EX-A").json()["comparison"][0]["difference_db"] == 2.5
    )
    assert [(r["planned"], r["done"]) for r in client.get(f"{BASE}/plan").json()["plan"]] == [
        (3, 1),
        (2, 0),
    ]
    assert client.get(f"/api/v1/sweep/{PAGER}/signals/{PAGER}").status_code == 404
    world.pg.execute(
        """INSERT INTO viewer_derived.sweep(id,low_hz,cell_hz,radios)
        VALUES(%s,0,1000,ARRAY['EX-D'])""",
        (PAGER,),
    )
    assert client.get("/api/v1/sweep").json()["snapshot"]["id"] == PAGER
    assert client.get(f"/api/v1/sweep?snapshot={SNAPSHOT}").json() == summary
    world.pg.execute("DELETE FROM viewer_derived.sweep WHERE id=%s", (SNAPSHOT,))
    assert client.get(f"/api/v1/sweep?snapshot={SNAPSHOT}").status_code == 404


def test_sweep_snapshot_replies(world: World) -> None:
    fill(world.pg)
    record = world.pg.execute(
        """INSERT INTO viewer_derived.sweep(id,imported,low_hz,cell_hz,radios)
        VALUES(gen_random_uuid(),now()+interval '1 hour',148000000,4000000,ARRAY['EX-A'])
        RETURNING id"""
    ).fetchone()
    assert record is not None
    newer = str(record[0])
    world.pg.execute(
        """INSERT INTO viewer_derived.sweep_signal(sweep,position,key,scan,hz,type,heard,covered,duty,levels)
        VALUES (%s,1,gen_random_uuid(),'main',150000000,'EX pager',1,4,0.25,'{"EX-A":24}'),
               (%s,2,gen_random_uuid(),'main',150300000,'EX new',1,2,0.5,'{"EX-A":7}')""",
        (newer, newer),
    )
    client = world.browser()
    saved = client.get("/api/v1/sweep/snapshots").raise_for_status().json()
    assert [s["id"] for s in saved["snapshots"]] == [newer, SNAPSHOT]
    assert saved["after"] is None
    url = f"/api/v1/sweep/{newer}/diff"
    diff = client.get(url, params={"baseline": SNAPSHOT}).raise_for_status().json()
    assert [
        (r["type"], r["change"], r["before_count"], r["after_count"]) for r in diff["changes"]
    ] == [
        ("EX pager", "shifted", 1, 1),
        ("EX mesh", "vanished", 1, 0),
        ("EX new", "new", 0, 1),
    ]
    shifted, vanished, new = diff["changes"]
    assert shifted["radio"] == "EX-A" and shifted["power_delta_db"] == 5
    assert shifted["occupancy_delta"] == pytest.approx(1 / 16 - 1 / 6)
    for row in (vanished, new):
        assert row["radio"] is row["power_delta_db"] is row["occupancy_delta"] is None
    assert client.get(url).status_code == 400
    assert client.get(url, params={"baseline": newer}).status_code == 400


def test_sorted_sweep_pages(world: World) -> None:
    fill(world.pg)
    world.pg.execute(
        """INSERT INTO viewer_derived.sweep_plan(sweep,position,centre_hz,radio,start_t,seconds,usable_hz)
        SELECT %s,i,150000000+i,'EX-A','2025-02-01T09:00Z',i,100000 FROM generate_series(3,53) AS i""",
        (SNAPSHOT,),
    )
    world.pg.execute(
        "UPDATE viewer_derived.sweep_plan SET seconds=1,usable_hz=100000 WHERE sweep=%s AND position=2",
        (SNAPSHOT,),
    )
    world.pg.execute(
        """INSERT INTO viewer_derived.sweep_source(sweep,position,state,samples_present,rate_hz)
        SELECT %s,i,'complete',true,4000000 FROM generate_series(3,53) AS i""",
        (SNAPSHOT,),
    )
    world.pg.execute(
        """INSERT INTO viewer_derived.sweep_pair(sweep,centre_hz,a,b,difference_db,bins)
        VALUES (%s,154000000,'EX-A','EX-B',3,2)""",
        (SNAPSHOT,),
    )
    world.pg.execute(
        """INSERT INTO viewer_derived.sweep_quiet(sweep,centre_hz,radio,rate_hz,usable_hz,report)
        SELECT %s,150000000+i,r,100000*i,100000,
        '{"answer":"not enough data","recordings":0,"expected":1,"verdict":null,
        "carrier_db":null,"steady_db":null,"burst_db":null,"faint":[]}'::jsonb
        FROM (VALUES (1,'EX-A'),(2,'EX-B')) AS rates(i,r)""",
        (SNAPSHOT,),
    )
    client = world.browser()
    paths = client.get("/api/v1/openapi.json").raise_for_status().json()["paths"]

    def published_sort(tab: str) -> Validator:
        parameters = paths[f"/api/v1/sweep/{{snapshot}}/{tab}"]["get"]["parameters"]
        sort = next((param for param in parameters if param["name"] == "sort"), None)
        assert sort is not None, f"Sweep {tab} does not describe its sort parameter"
        return Draft202012Validator(sort["schema"])

    def results(tab: str, sort: str, **extra: str) -> dict:
        published_sort(tab).validate(sort)
        return client.get(f"{BASE}/{tab}", params={"sort": sort, **extra}).raise_for_status().json()

    first = results("plan", "-seconds")
    assert [row["seconds"] for row in first["plan"]] == list(range(53, 3, -1))
    assert [
        row["seconds"] for row in results("plan", "-seconds", after=str(first["after"]))["plan"]
    ] == [3, 1, None]
    grouped = results("slices", "-seconds", receiver="EX-A")
    assert grouped["total"] == grouped["visits"] == 52
    assert [row["seconds"] for row in grouped["slices"]] == list(range(53, 3, -1))
    assert [
        row["recording"] for row in results("sources", "-recording", offset="50")["sources"]
    ] == [3, 2]
    assert [row["rate_hz"] for row in results("quiet", "-rate")["quiet"]] == [200000, 100000]
    pair = results("compare", "-difference", a="EX-B", b="EX-A")
    assert [row["difference_db"] for row in pair["comparison"]] == [2.5, -3]
    for tab in ("plan", "slices", "sources", "quiet", "compare"):
        assert not published_sort(tab).is_valid("nonexistent")
        assert client.get(f"{BASE}/{tab}", params={"sort": "nonexistent"}).status_code == 400


def test_fixed_pages_and_first_page_cost(world: World) -> None:
    fill(world.pg)
    world.pg.execute(
        """INSERT INTO viewer_derived.sweep_signal
        (sweep,position,key,scan,hz,type,first_t,last_t,levels)
        SELECT %s,i,gen_random_uuid(),'main',200000000+i,'EX tie','2025-02-01','2025-02-01','{"EX-A":0}'
        FROM generate_series(5,50004) i""",
        (SNAPSHOT,),
    )
    world.pg.execute("ANALYZE viewer_derived.sweep_signal")
    client = world.browser()
    started = perf_counter()
    first = client.get(f"{BASE}/signals").json()
    print("First 50 from 50,004 signals (ms)", round(1000 * (perf_counter() - started)))
    assert first["next"] == 50
    assert first["signals"][0]["type"] == "EX tie"
    second = client.get(f"{BASE}/signals?offset=50").json()
    assert len({r["key"] for r in first["signals"] + second["signals"]}) == 100
    last = client.get(f"{BASE}/signals?offset=50000").json()
    assert last["next"] is None
    assert [r["type"] for r in last["signals"]] == ["EX pager", "EX mesh"]
