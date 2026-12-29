"""Follow invented calls through two independent viewer sessions."""

from __future__ import annotations

from datetime import datetime, timedelta
from statistics import median
from time import perf_counter

from psycopg import AsyncCursor

from tests.viewer.data import Recording, calls
from tests.viewer.test_calls import group, keys
from tests.viewer.test_edits import World, change, world
from tests.viewer.test_receptions import _choose, _read
from tests.viewer.test_refresh import catch_up, load

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]

PATH = "/api/v1/follows"
GROUP = {"identities": [{"id": f"dmr-group::{calls.GROUP}"}], "roles": ["group"]}


def follow(client, filters):
    response = client.post(PATH, json={"name": "Lamp", "filter": filters})
    assert response.status_code == 201, response.text
    return PATH + "/" + response.json()["id"]


def _fill(world: World, size: int) -> None:
    # Bypass the monthly routing trigger for this bulk fixture only. Both
    # physical destinations use the view's sequence and the source's month.
    monthly, binary = world.pg.execute("""SELECT to_regclass('radio.hot_event') IS NOT NULL,
        EXISTS(SELECT FROM pg_attribute WHERE attrelid='radio.event'::regclass
            AND attname='event_key_bytes')""").fetchone()
    column, value = ("event_key_bytes", "k") if binary else ("event_key", "encode(k,'hex')")
    for table, low, high in [("hot_event", 1, 30000), ("frame", 30001, size)]:
        if low > high:
            continue
        target = table if monthly else "event"
        sequence = "nextval('radio.event_id_seq')," if monthly else ""
        world.pg.execute(
            f"""INSERT INTO radio.{target}({"id," if monthly else ""}t,freq_hz,uid,{column},
                    recording_id,protocol_id,decoder_id,kind,checked)
                SELECT {sequence}t+n*interval '1 second'*(CASE WHEN kind='call' THEN 4 ELSE 1 END),
                    freq_hz,left(encode(k,'hex'),32)::uuid,
                    {value},recording_id,protocol_id,decoder_id,
                    CASE WHEN n<=30000 THEN kind ELSE 'frame' END,checked
                FROM (SELECT * FROM radio.event ORDER BY id LIMIT 1) source
                CROSS JOIN (SELECT n,sha256(int8send(n)) k FROM generate_series(%s::int,%s::int) n) keys""".encode(),
            (low, high),
        )
        world.pg.execute(f"ANALYZE radio.{target}".encode())


def _busy(world: World, size: int = 300_000) -> None:
    world.load("busy", ("a lantern", 1))
    catch_up(world)
    _fill(world, size)
    world.pg.execute("""INSERT INTO viewer_derived.reception(recording,key,t,signature,evidence)
        SELECT r.uid,e.event_key,e.t,decode(e.event_key,'hex'),'message'
        FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
        WHERE e.kind='message' ON CONFLICT DO NOTHING""")
    world.pg.execute("""INSERT INTO viewer_derived.search_item(recording,uid,event,t,freq_hz,kind,
            protocol,checked,encrypted,who,text,identities,names,tags,title)
        SELECT r.uid,e.uid,e.id,e.t,e.freq_hz,'message','example',e.checked,false,'{}',
            CASE WHEN e.id%10=0 THEN 'a beacon' ELSE 'a light' END,'{}','{}','{}','example'
        FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
        WHERE e.kind='message' ON CONFLICT DO NOTHING""")
    world.pg.execute("ANALYZE viewer_derived.reception,viewer_derived.search_item")


def test_busy_follows(world: World, subtests, monkeypatch) -> None:
    _busy(world)
    client = world.browser()
    for filters, expected in [
        ({"words": [{"text": "lantern"}]}, 1),
        ({"words": [{"text": "beacon"}]}, 3000),
        ({"types": ["example"], "kinds": ["message"]}, 30001),
    ]:
        with subtests.test(filters=filters):
            _timed_report(client, filters, expected, monkeypatch)


def _check_seeks(client, path, monkeypatch):
    # Inspect an extra read outside the timed sample, with the same viewer role.
    execute = AsyncCursor.execute
    scans = []

    async def explain(cursor, query, *args, **kwargs):
        if isinstance(query, bytes) and b"viewer.follow_seen" in query:
            async with cursor.connection.cursor() as probe:
                await execute(
                    probe, b"EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) " + query, *args, **kwargs
                )
                [[plan]] = await probe.fetchall()
                nodes = [plan[0]["Plan"]]
                for node in nodes:
                    nodes.extend(node.get("Plans", []))
                    if node.get("Relation Name") in ("event", "hot_event"):
                        rows = node["Actual Rows"] + node.get("Rows Removed by Filter", 0)
                        scans.append((node["Node Type"], node["Actual Loops"], rows))
        return await execute(cursor, query, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(AsyncCursor, "execute", explain)
        reply = client.get(path)
        assert reply.status_code == 200, reply.text
    print("event scans", scans)
    assert scans and not any(loops > 10 and rows > 1000 for _, loops, rows in scans), scans


def _timed_report(client, filters, expected, monkeypatch, unseen=0):
    path = follow(client, filters)
    times = []
    for _ in range(3):
        start = perf_counter()
        response = client.get(path)
        times.append(perf_counter() - start)
        assert response.status_code == 200, response.text
        report = response.json()
        assert report["new"] == expected and report["late"] == 0
        assert report["unseen_calls"] == unseen
    print(filters, times)
    assert median(times) < 2, "follow report exceeded two seconds"
    _check_seeks(client, path, monkeypatch)
    start = perf_counter()
    alert = client.post("/api/v1/alerts/preview", json={"follow": path.rsplit("/", 1)[1]})
    print("preview", perf_counter() - start)
    assert alert.status_code == 200, alert.text
    assert alert.json()["count"] == expected
    marked = client.post(path + "/seen", json={"marker": report["marker"]})
    assert marked.status_code == 200, marked.text
    after = client.get(path).json()
    assert after["new"] == after["late"] == after["unseen_calls"] == 0


def test_busy_grouped_calls(world: World, monkeypatch) -> None:
    load(world, calls.long(1))
    catch_up(world)
    group(world)
    _fill(world, 30000)
    world.pg.execute("""INSERT INTO radio.call(
        event_id,status,mp3,observed_encrypted,observed_available,restricted)
        SELECT id,'audio','example.mp3',false,true,false FROM radio.event ON CONFLICT DO NOTHING""")
    world.pg.execute("""INSERT INTO radio.conversation_members(conversation,ordinal,call)
        SELECT conversation,ordinal+e.id,e.id FROM radio.conversation_members CROSS JOIN radio.event e
        WHERE e.id<>call""")
    world.pg.execute("UPDATE radio.conversation_members SET copy_of=call-1 WHERE call%20=0")
    world.pg.execute("""INSERT INTO viewer_derived.reception(recording,key,t,signature,evidence)
        SELECT r.uid,e.event_key,e.t,decode(e.event_key,'hex'),'call'
        FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id ON CONFLICT DO NOTHING""")
    world.pg.execute("ANALYZE radio.call,radio.conversation_members,viewer_derived.reception")
    _timed_report(
        world.browser(), {"types": ["dmr"], "kinds": ["call"]}, 28501, monkeypatch, unseen=28501
    )


def test_followed_word_in_live_edits_and_unindexed_calls(world: World) -> None:
    keys = world.load("notes", ("a lantern", 1), ("a lamp", 2))
    load(world, calls.long(1))
    catch_up(world)
    client = world.browser()
    change(client, "name", "Lantern", subject="dmr-radio::EX-40")
    path = follow(client, {"words": [{"text": "lantern"}]})
    before = client.get(path).json()
    assert before["new"] == 2 and before["unseen_calls"] == 1
    change(client, "note", "lantern", keys["a lamp"])
    assert client.post(path + "/seen", json={"marker": before["marker"]}).status_code == 409
    current = client.get(path).json()
    assert current["new"] == 3 and current["unseen_calls"] == 1
    load(world, calls.long(3), version="2")
    assert client.post(path + "/seen", json={"marker": current["marker"]}).status_code == 409
    updated = client.get(path).json()
    assert updated["new"] == 4 and updated["unseen_calls"] == 2
    assert client.post(path + "/seen", json={"marker": updated["marker"]}).status_code == 200
    late = world.load("late", ("an old lamp", 3))
    change(client, "note", "lantern", late["an old lamp"])
    after = client.get(path).json()
    assert after["new"] == after["unseen_calls"] == 0 and after["late"] == 1
    assert after["items"][0]["key"] == late["an old lamp"]


def test_browsers_share_only_explicit_marks(world: World) -> None:
    load(world, calls.recordings()[0])
    catch_up(world)
    first, second = world.browser(), world.browser()
    change(first, "name", "Example speaker", subject="dmr-radio::EX-301")
    path = follow(first, GROUP)
    before = first.get(path).json()
    assert before["calls"] == 4 and before["marked"] is None
    assert [p["value"] for p in before["participants"]] == ["EX-301", "EX-302"]
    assert before["participants"][0]["name"] == "Example speaker"
    other = second.get(path).json()
    assert other["new"] == 4 and other["late"] == 0
    assert other["last"].startswith("2025-07-10T17:00:07")
    # An old recording arrives between opening the page and pressing the button.
    late = Recording("behind", "EX-Receiver-3", calls.SIX - timedelta(hours=1), calls.CHANNEL)
    late.add("calls", "dmr", **calls.lamp(10, "behind", source="EX-303"))
    load(world, late)
    assert first.post(path + "/seen", json={"marker": before["marker"]}).status_code == 200
    assert second.post(path + "/seen", json={"marker": other["marker"]}).status_code == 409
    later = second.get(path).json()
    assert later["new"] == later["calls"] == later["total_participants"] == 0
    assert later["late"] == 1 and later["items"][0]["late"]
    assert later["queue"][0]["key"] == keys(world)["ex-lamp-behind.mp3"]
    assert second.post(path + "/seen", json={"marker": later["marker"]}).status_code == 200
    marked = first.get(path).json()
    assert marked["late"] == 0
    start = datetime.fromisoformat(marked["marked"]) + timedelta(microseconds=1)
    fresh = Recording("fresh", "EX-Receiver-4", start, calls.CHANNEL)
    fresh.add("calls", "dmr", **calls.lamp(0, "fresh", source="EX-304"))
    load(world, fresh)
    catch_up(world)
    now = first.get(path).json()
    assert now["calls"] == 1 and now["late"] == 0
    assert [p["value"] for p in now["participants"]] == ["EX-304"]
    assert len(now["week"]) == 7 and sum(d["count"] for d in now["week"]) == 1
    assert second.delete(path).status_code == 200
    assert first.get(PATH).json()["follows"] == []


def test_queue_uses_preferred_reception_and_separation(world: World) -> None:
    for recording in calls.recordings():
        load(world, recording)
    catch_up(world)
    client = world.browser()
    path = follow(client, {"identities": [{"id": "dmr-radio::EX-302"}]})
    assert client.get(path).json()["calls"] == 2
    group(world)
    report = client.get(path).json()
    assert report["calls"] == 2
    item = report["items"][1]
    copies = _read(client, {"key": item["key"], "recording": item["rec"]})["items"]
    other = next(one for one in copies if one["key"] != item["key"])
    _choose(client, copies, {"key": other["key"], "recording": other["recording"]})
    # The other transmission was heard but has no stored sound.
    assert client.get(path).json()["queue"] == [{"key": other["key"], "rec": other["recording"]}]
    _choose(client, copies, "separate")
    assert client.get(path).json()["calls"] == 3


def test_new_tag_after_opening_cannot_be_silently_marked(world: World) -> None:
    load(world, calls.recordings()[0])
    catch_up(world)
    client = world.browser()
    path = follow(client, {"tags": ["Lamp"]})
    empty = client.get(path).json()
    assert empty["calls"] == 0
    change(client, "tag", True, keys(world)["ex-lamp-one.mp3"], tag="Lamp")
    assert client.post(path + "/seen", json={"marker": empty["marker"]}).status_code == 409
    current = client.get(path).json()
    assert current["calls"] == 1 and current["marked"] is None


def test_silent_calls_do_not_fill_the_queue(world: World) -> None:
    recording = calls.long(101)
    for _, row in recording.rows[1:]:
        row["file"] = ""
    load(world, recording)
    catch_up(world)
    client = world.browser()
    path = follow(client, {"frequencies": [{"hz": calls.CHANNEL + 150_000}]})
    report = client.get(path).json()
    assert report["calls"] == report["unseen_calls"] == 101
    key = keys(world)["ex-long-0.mp3"]
    assert [one["key"] for one in report["queue"]] == [key], (
        "silent calls displaced the stored call"
    )
    assert report["audible_calls"] == 1
    # Stored sound is not enough when a later decoder marks the body protected.
    world.pg.execute(
        """UPDATE radio.event SET fields='{"decoded":{"protected":true}}' WHERE event_key=%s""",
        (key,),
    )
    protected = client.get(path).json()
    assert protected["queue"] == [] and protected["calls"] == 101
    assert protected["audible_calls"] == 0
    assert client.post(path + "/seen", json={"marker": protected["marker"]}).status_code == 200
    assert client.get(path).json()["unseen_calls"] == 0


def test_channel_keeps_lists_bounded(world: World) -> None:
    load(world, calls.long(150))
    catch_up(world)
    client = world.browser()
    path = follow(client, {"frequencies": [{"hz": calls.CHANNEL + 150_000}]})
    report = client.get(path).json()
    assert report["calls"] == report["unseen_calls"] == report["audible_calls"] == 150
    assert len(report["items"]) == 20 and len(report["queue"]) == 100
    assert report["queue"][0]["key"] == keys(world)["ex-long-149.mp3"]
    params = {"queue_offset": 100, "marker": report["marker"]}
    more = client.get(path, params=params).json()
    expected = keys(world)
    assert [item["key"] for item in more["queue"]] == [
        expected[f"ex-long-{i}.mp3"] for i in reversed(range(50))
    ]
    assert client.get(path, params={"queue_offset": -1}).status_code == 400
    assert client.post(path + "/seen", json={"marker": report["marker"]}).status_code == 200
    assert client.get(path, params=params).status_code == 409
