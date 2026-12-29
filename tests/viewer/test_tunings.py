"""One search result per transmission, through the real importer, viewer and export worker."""

import json

import pytest

from airsweeper.viewer import jobs
from airsweeper.viewer.query import Filter, search
from tests.viewer.data import Recording, calls, messages
from tests.viewer.test_calls import group
from tests.viewer.test_edits import EVENT_READS, World, change, world
from tests.viewer.test_export import Exports, exports
from tests.viewer.test_refresh import catch_up, load
from tests.viewer.test_search import ask, everything, total

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["exports", "world"]


def test_matching_tunings(exports: Exports) -> None:
    client, store = exports.client, exports.world
    made = Recording("tunings", "EX-T", calls.SIX, calls.CHANNEL)
    recording = made.source["uid"][:32]
    wanted = {"recordings": [recording]}
    marker = ask(client, filter=wanted)["marker"]
    text = {"text": "Turn the handle", "address": "EX-300", "function": 2}
    for offset, strength in ((0, 14), (200, 35), (400, 17)):
        made.heard("pocsag", 10, snr_db=strength, frequency_hz=made.centre + offset, decoded=text)
    made.heard("pocsag", 10, channel=1, decoded=text)
    made.heard("pocsag", 10, frequency_hz=made.centre + 600, decoded=text | {"address": "EX-301"})
    made.heard("pocsag", 11, decoded=text)
    load(store, made)
    catch_up(store)
    rows = everything(client, filter=wanted)
    assert rows[0]["freq_hz"] == made.centre
    assert sorted(r["freq_hz"] - made.centre for r in rows[1:]) == [200, 600, 12500]
    assert ask(client, "/arrivals", marker=marker, filter=wanted)["count"] == 4
    assert total(client, filter=wanted, marker=marker)["count"] == 0
    assert total(client, filter=wanted)["count"] == 4
    assert total(client, q="id:pocsag::EX-300")["count"] == 3
    [identity] = ask(client, "/identities", q="id:pocsag::EX-300")["identities"]
    assert [use["events"] for use in identity["uses"]] == [3]
    assert [r["key"] for r in everything(client, q="text:handle")] == [r["key"] for r in rows]
    seen, after = [], {}
    for _ in range(10):
        page = client.get(
            "/api/v1/messages", params={"filter": json.dumps(wanted), "limit": 1, **after}
        ).json()
        seen.extend(page["items"])
        if not page["after"]:
            break
        after = {"after": page["after"]}
    assert page["after"] is None
    assert [r["key"] for r in seen] == [r["key"] for r in rows]
    assert total(client, filter=page["filter"])["count"] == 4
    frozen = client.post("/api/v1/search/freeze", json={"filter": page["filter"]}).json()
    assert frozen["items"] == 4
    job = exports.ask(format="json", selection=frozen["selection"])
    exports.claim()
    assert [r["key"] for r in json.loads(exports.finish(job))["items"]] == [r["key"] for r in rows]

    body = {"kind": "tag", "value": True, "tag": "Shown", "selection": frozen["selection"]}
    assert client.post("/api/v1/changes", json=body).status_code == 202
    task = store.run(lambda conn: jobs.claim(conn, exports.worker, "quick"))
    assert task
    store.run(lambda conn: jobs.step(conn, task, exports.worker))
    assert [r["key"] for r in everything(client, q="tag:Shown")] == [r["key"] for r in rows]

    [weak] = everything(client, filter=wanted | {"frequencies": [{"hz": made.centre + 400}]})
    change(client, "tag", True, weak["key"], tag="Keep")
    change(client, "note", "Spindle", weak["key"])
    change(client, "favourite", True, weak["key"])
    for q in ("tag:Keep", "note:Spindle", "has:favourite"):
        assert [r["key"] for r in everything(client, q=q)] == [weak["key"]]
    best = next(r for r in rows if r["snr_db"] == 35)
    detail = client.get(f"/api/v1/items/{best['key']}", params={"recording": recording}).json()
    copies = detail["copies"]
    assert {one["freq_hz"] - made.centre for one in copies} == {0, 400}
    edited = next(one for one in copies if one["key"] == weak["key"])
    assert edited["tags"] == ["Keep"] and edited["note"] and edited["favourite"]


def test_grouped_calls(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    made = calls.tuned()
    load(world, made)
    catch_up(world)
    group(world)
    client = world.browser()
    rows = everything(client, q="kind:call")
    assert [one["snr_db"] for one in rows] == [21, 21]
    assert total(client, q="kind:call")["count"] == 2
    # Sound has an exact total even when the list is too long to count by walking it.
    monkeypatch.setattr(search, "COUNTED", 1)
    assert ask(client, "/count", q="has:audio") == {"count": 2, "state": "exact", "after": None}
    assert ask(client, "/count", q="has:audio", routine="")["count"] == 0
    assert [
        one["snr_db"]
        for one in everything(client, filter={"frequencies": [{"hz": made.centre + 900}]})
    ] == [12, 12]


def test_checked_clear_reports(world: World) -> None:
    made = Recording("report-checks", "EX-T", calls.SIX, calls.CHANNEL)
    for second, passed in ((19, True), (20, False), (21, None)):
        made.heard(
            "rs41", second, passed, decoded={"type": "rs41", "telemetry": {"frame": second + 33}}
        )
    load(world, made)
    catch_up(world)
    client = world.browser()
    scope = {"recordings": [made.source["uid"][:32]], "message_group": "reports", "types": ["rs41"]}
    for enabled, frames in ((True, [52]), (False, [54, 53, 52])):
        wanted = scope | {"checked_clear": enabled}
        reply = client.get("/api/v1/messages", params={"filter": json.dumps(wanted)})
        assert reply.status_code == 200, reply.text
        page = reply.json()
        assert [row["report"] for row in page["items"]] == [
            f"Sonde: rs41 · Frame: {frame}" for frame in frames
        ]
        assert total(client, filter=page["filter"], marker=page["marker"])["count"] == len(frames)


def test_protocol_reports(world: World) -> None:
    made = Recording("reports", "EX-T", calls.SIX, calls.CHANNEL)
    messages.reports(made)
    made.heard("aprs", 20, decoded={"type": "UI", "report": {"kind": "weather"}})
    made.heard(
        "dfm", 22, decoded={"type": "dfm", "telemetry": {"frame": {"nested": 1}, "temp": True}}
    )
    made.heard("pocsag", 21, decoded={"type": "tone"})
    load(world, made)
    catch_up(world)
    client = world.browser()
    scope = {"recordings": [made.source["uid"][:32]]}
    wanted = scope | {"message_group": "reports"}
    reply = client.get("/api/v1/messages", params={"filter": json.dumps(wanted)})
    assert reply.status_code == 200, reply.text
    page = reply.json()
    assert [row["report"] for row in page["items"]] == [
        "Sonde: dfm",
        "Report: UI",
        "Sonde: rs41 · Frame: 52 · Temperature (C): -4.5",
        "Packet: PHY frame · Hop limit: 2",
        "Packet: PHY frame · Spreading factor: 8 · Baud: 488.28125",
        "Frame: AVLC",
        "Label: EX · Mode: 2 · Block: 3",
    ]
    assert total(client, filter=page["filter"], marker=page["marker"])["count"] == 7
    default = client.get("/api/v1/messages", params={"filter": json.dumps(scope)})
    assert default.json()["items"] == []


def test_pager_frames_and_named_signals(world: World) -> None:
    made = Recording("frames", "EX-T", calls.SIX, calls.CHANNEL)
    for step, passed in ((0, False), (100, True)):
        hz = made.centre + step
        made.heard(
            "pocsag", 7, passed, frequency_hz=hz, decoded={"address": "EX-5", "type": "tone"}
        )
        made.add("observations", "example", 8, frequency_hz=hz, snr_db=10 + step / 10)
    load(world, made)
    catch_up(world)
    client = world.browser()
    for given in ({"message_group": "pages"}, {"kinds": ["signal"]}, {"kinds": ["frame"]}):
        assert [r["freq_hz"] for r in everything(client, filter=given)] == [made.centre + 100]
        assert total(client, filter=given)["count"] == 1
    assert total(client, routine="")["count"] == 1


def test_disputed_pages_keep_distinct_readings_without_a_recipient(world: World) -> None:
    made = Recording("disputed", "EX-T", calls.SIX, calls.CHANNEL)
    page = {"time_basis": "address", "speed": 1200, "function": 3, "corrected_bits": 1}
    for offset, address, text in (
        (0, "EX-5", "pear"),
        (100, "EX-5", "pear"),
        (200, "EX-6", "tree"),
    ):
        made.heard(
            "pocsag",
            7,
            frequency_hz=made.centre + offset,
            decoded=page | {"address": address, "text": text},
        )
    load(world, made)
    catch_up(world)
    client = world.browser()
    given = {"message_group": "messages", "recordings": [made.source["uid"][:32]]}
    found = everything(client, filter=given)
    assert sorted(row["text"] for row in found) == ["pear", "tree"]
    assert all(not row["identities"] for row in found)
    assert total(client, filter=given)["count"] == 2


def test_pager_clock_decision_survives_sync_and_refresh(world: World) -> None:
    made = Recording("clock", "EX-T", calls.SIX, calls.CHANNEL)
    page = {"address": "EX-5", "time_basis": "address", "speed": 1200, "function": 3}
    made.heard(
        "pocsag",
        1,
        decoded=page | {"text": "pear", "corrected_bits": 2, "certainty": "alternative"},
    )
    made.heard(
        "pocsag", 2, decoded=page | {"text": "plum", "corrected_bits": 1, "certainty": "preferred"}
    )
    load(world, made)
    catch_up(world)
    client = world.browser()
    assert not everything(client, q="text:pear")
    [kept] = everything(client, q="text:plum")
    assert kept["identities"]
    [other] = everything(client, filter={"message_group": "pages"})
    assert not other["identities"] and other["text"] is None

    # Another tuning supplies a better reading. A refresh must withdraw
    # the earlier document and its party, and publish the newly preferred one.
    made.heard(
        "pocsag",
        2.002,
        frequency_hz=made.centre + 500,
        decoded=page | {"text": "pear", "corrected_bits": 0},
    )
    load(world, made, "2")
    catch_up(world)
    assert not everything(client, q="text:plum")
    [winner] = everything(client, q="text:pear")
    assert winner["freq_hz"] == made.centre + 500 and winner["identities"]
    others = everything(client, filter={"message_group": "pages"})
    assert len(others) == 2 and all(not row["identities"] for row in others)


def test_message_candidates_include_handset_headers_before_refresh(world: World) -> None:
    made = Recording("headers", "EX-T", calls.SIX, calls.CHANNEL)
    made.heard("dmr-data", 1, decoded={"type": "text"})
    made.heard("dmr", 2, application="TMS", message_type=0)
    made.heard("dmr", 3, decoded={"type": "defined short data", "defined_format": 4})
    made.heard("dmr", 4, decoded={"type": "UDT", "udt_format": 3})
    made.heard("dmr", 5, decoded={"type": "UDT", "udt_format": 5})
    made.heard("dmr", 6, application="TMS", acknowledgement=True)
    load(world, made)
    client = world.browser()
    page = client.get("/api/v1/messages").json()
    assert [r["t"][17:19] for r in page["items"]] == ["04", "03", "02", "01"]
    assert total(client, filter=page["filter"])["count"] == 4
    frozen = client.post("/api/v1/search/freeze", json={"filter": page["filter"]}).json()
    assert frozen["items"] == 4


@pytest.mark.parametrize(
    ("group_name", "expected"), [("pages", "pocsag"), ("batches", "pocsag-512-batch")]
)
def test_pager_lists_skip_unrelated_frames(world: World, group_name: str, expected: str) -> None:
    made = Recording("gap", "EX-T", calls.SIX, calls.CHANNEL)
    made.heard("pocsag", 1, decoded={"address": "EX-5", "type": "tone"})
    made.heard("pocsag-512-batch", 2, decoded={"type": "batch"})
    made.heard("example", 3, decoded={"type": "state"})
    load(world, made)
    world.pg.execute("""INSERT INTO radio.event(t,freq_hz,uid,event_key_bytes,recording_id,decoder_id,protocol_id,kind,checked)
        SELECT t+i*interval '1 second',freq_hz,md5(i::text)::uuid,decode(repeat(md5(i::text),2),'hex'),recording_id,decoder_id,protocol_id,kind,checked
        FROM (SELECT e.* FROM radio.event e JOIN radio.protocol p ON p.id=e.protocol_id WHERE p.name='example') seed
        CROSS JOIN generate_series(1,3000) i""")
    world.pg.execute("ANALYZE radio.hot_event,radio.frame,radio.archived_fact")
    world.pg.execute("ANALYZE radio.protocol")

    async def read(conn):
        page = await search.page(conn, Filter(message_group=group_name))
        assert [row["type"] for row in page["items"]] == [expected]
        assert page["after"] is None
        # Include heap reads through indexes as well as a scan of the whole table.
        [(visited,)] = await (await conn.execute(EVENT_READS)).fetchall()
        assert visited < 100, f"Read {visited} events to find a single pager frame"

    world.run(read)
