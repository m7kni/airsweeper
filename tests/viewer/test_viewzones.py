"""Civil buckets through the viewer's HTTP routes, using invented recordings."""

from datetime import UTC, datetime

from tests.reader_results import Reading, publisher
from tests.viewer.data import TRUNKED, Recording
from tests.viewer.test_day import publish, read
from tests.viewer.test_edits import World, digest, world
from tests.viewer.test_refresh import load

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]
RADIO = "dmr-radio::EX-Clock"
SUMMER = "2025-07-07"
AUTUMN = "2025-10-26"


def fixture() -> list[Recording]:
    recordings = []
    for instant in (
        "2025-07-06T23:00:00",
        "2025-10-25T23:00:00",
        "2025-10-26T00:00:00",
        "2025-10-26T01:00:00",
        "2025-10-27T00:00:00",
    ):
        start = datetime.fromisoformat(instant).replace(tzinfo=UTC)
        part = Recording(f"clock-{len(recordings)}", "EX-Clock", start, TRUNKED)
        part.add("calls", "dmr", 1800, slot=1, source="EX-Clock", status="no audio")
        recordings.append(part)
    return recordings


def test_civil_buckets(world: World) -> None:
    for part in fixture():
        load(world, part)
    publish(world)
    client = world.browser()
    old = read(client, SUMMER)
    utc = read(client, SUMMER, zone="UTC")
    assert old["from"] == "2025-07-06T23:00:00.000000Z" and old["page"]["counts"]["call"] == 1
    assert utc["from"] == "2025-07-07T00:00:00.000000Z", (
        "Day must start at midnight in the requested zone"
    )
    assert utc["state"] == "absent" and utc["calendar"] == ["2025-07-06"]
    shifted = read(client, "2025-07-06", zone="UTC")
    assert shifted["page"]["counts"]["call"] == 1 and shifted["page"]["seconds"] == 3600
    assert shifted["page"]["channels"][0]["items"] == 1
    assert shifted["page"]["first"]["protocol"]["items"][0]["t"] == "2025-07-06T23:30:00.000000Z"

    def get(route: str, **params) -> dict:
        reply = client.get(f"/api/v1/{route}", params=params)
        assert reply.status_code == 200, reply.text
        return reply.json()

    bounds = {"from": "2025-07-06T23:29:00Z", "to": "2025-07-07T00:00:00Z"}
    old = get("identities/one", id=RADIO, **bounds)
    local = get("identities/one", id=RADIO, zone="Europe/London", marker=old["marker"], **bounds)
    assert old["hourly"][6][23] == local["hourly"][0][0] == 1
    assert old["first"] == local["first"] == "2025-07-06T23:30:00.000000Z"
    assert old["events"] == local["events"] == sum(map(sum, local["hourly"])) == 1
    repeated = get(
        "identities/one",
        id=RADIO,
        zone="Europe/London",
        **{
            "from": "2025-10-26T00:00:00Z",
            "to": "2025-10-26T02:00:00Z",
        },
    )
    assert repeated["hourly"][6][1] == repeated["events"] == 2

    rows = get("coverage/gaps", day=AUTUMN, zone="Europe/London")["rows"]
    assert [row["start"] for row in rows] == [
        "2025-10-25T23:00:00Z",
        "2025-10-26T00:00:00Z",
        "2025-10-26T01:00:00Z",
    ]
    assert [row["end"] for row in rows] == [
        "2025-10-26T00:00:00Z",
        "2025-10-26T01:00:00Z",
        "2025-10-26T02:00:00Z",
    ]
    assert [row["unready"] for row in rows] == [1, 1, 1]
    assert get("coverage/gaps", day=AUTUMN)["rows"] == rows[1:]
    assert get("coverage/gaps", **{"from": rows[1]["start"], "to": rows[1]["end"]})["possible"] == 1

    for route, params in (
        ("day", {"date": SUMMER}),
        ("identities/one", {"id": RADIO}),
        ("coverage/gaps", {"day": AUTUMN}),
    ):
        reply = client.get(f"/api/v1/{route}", params={**params, "zone": "Not/AZone"})
        assert reply.status_code == 400 and reply.json()["error"]["code"] == "bad_zone"
    spring = read(client, "2026-03-29", zone="Europe/London")
    assert spring["to"] == "2026-03-29T23:00:00.000000Z"


def test_local_day_retains_events_without_duration(world: World) -> None:
    start = datetime(2025, 1, 1, 23, 50, tzinfo=UTC)
    part = Recording("unknown-length", "EX-Clock", start, TRUNKED)
    event = Reading(
        digest("example-after-midnight"),
        "example",
        "message",
        "2025-01-02T00:01:00Z",
        TRUNKED,
        {"text": "Example note", "passed": 1},
        {},
    )
    publisher(world.pg, world.folder)(
        "example",
        "first",
        [event],
        recording=part.source | {"seconds": None},
    )
    publish(world)
    client = world.browser()
    chosen = "2025-01-02"
    assert read(client, chosen)["page"]["counts"]["message"] == 1
    local = read(client, chosen, zone="UTC")
    assert chosen in local["calendar"], "Event-bearing day must remain in the local calendar"
    assert local["calendar"] == ["2025-01-01", chosen]
    assert local["state"] == "ready"
    page = local["page"]
    assert page["counts"]["message"] == 1
    assert page["recordings"] == page["incomplete"] == 1
    assert page["seconds"] == 0 and not page["bands"]
    [channel] = page["channels"]
    assert channel["hz"] == TRUNKED and channel["items"] == 1
    assert channel["seconds"] == 0 and channel["rate"] is None
    latest = client.get("/api/v1/day", params={"zone": "UTC"})
    assert latest.status_code == 200, latest.text
    assert latest.json()["date"] == chosen


def test_local_day_counts_each_public_device_once_per_event(world: World) -> None:
    events = [
        Reading(
            digest(f"example-device-{n}"),
            "sensor",
            "frame",
            f"2025-01-01T09:00:0{n}Z",
            TRUNKED,
            {"passed": 1},
            {
                "parties": [
                    {"scheme": "sensor", "value": "EX-A", "role": "device", "network": net}
                    for net in nets
                ]
            },
        )
        for n, nets in enumerate((("one", "two"), ("one",)))
    ]
    publisher(world.pg, world.folder)("example", "first", events)
    publish(world)
    assert world.pg.execute(
        "SELECT count(*) FROM radio.event_party WHERE role='device'"
    ).fetchone() == (3,)
    client = world.browser()
    [old] = read(client, "2025-01-01")["page"]["devices"]
    [local] = read(client, "2025-01-01", zone="UTC")["page"]["devices"]
    assert old["id"] == local["id"] == "sensor::EX-A"
    assert old["reports"] == 2
    assert local["reports"] == 2, "Two network parties on one event are one public device report"
