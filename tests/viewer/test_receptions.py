"""Invented overlaps through the viewer, real worker summaries, grouping and export."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

from starlette.testclient import TestClient

from airsweeper.viewer.refresh import search_items
from tests.viewer.data import Recording, calls
from tests.viewer.test_calls import ask, group, keys
from tests.viewer.test_edits import World, change, world
from tests.viewer.test_export import Exports, exports, table
from tests.viewer.test_refresh import catch_up, follow_edits, load, on, remove

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["exports", "world"]


def _url(item: dict) -> str:
    return f"/api/v1/items/{item['key']}/receptions?recording={item['recording']}"


def _read(client: TestClient, item: dict) -> dict[str, Any]:
    reply = client.get(_url(item))
    assert reply.status_code == 200, reply.text
    return reply.json()


def _choose(client: TestClient, items: list[dict], choice: Any, status: int = 200) -> None:
    refs = [{"key": item["key"], "recording": item["recording"]} for item in items]
    reply = client.post(_url(items[0]), json={"items": refs, "choice": choice})
    assert reply.status_code == status, reply.text


def test_one_receiver_overlapping_times_and_a_different_band(world: World) -> None:
    first = Recording("first", "EX-A", calls.SIX, calls.CHANNEL)
    second = Recording("second", "EX-A", calls.SIX + timedelta(minutes=30), calls.CHANNEL)
    other = Recording("other", "EX-B", calls.SIX, calls.CHANNEL + 20_000_000)
    for recording, offset in ((first, 1800), (second, 0), (other, 1800)):
        for n in range(5):
            text = "different" if n == 1 and recording is second else f"example {n}"
            delay = 2 if n == 2 and recording is second else 0
            source = "EX-2" if n == 3 and recording is second else "EX-1"
            recording.heard(
                "dmr", offset + 10 + n * 10 + delay, decoded={"text": text, "source": source}
            )
        recording.heard("dmr", offset + 123, decoded={"type": "control"})
        load(world, recording)
    world.pg.execute(
        "UPDATE radio.event SET encrypted=true WHERE t=%s", (calls.SIX + timedelta(seconds=1850),)
    )
    # Two receptions can have the very same full public key. The recording still matters.
    world.pg.execute(
        """UPDATE radio.event e SET uid=v.uid,event_key_bytes=v.event_key_bytes FROM radio.event v
        JOIN radio.recording r ON r.id=v.recording_id WHERE r.uid=%s AND e.t=v.t AND e.freq_hz=v.freq_hz
        AND v.t=%s AND e.id<>v.id""",
        (first.source["uid"][:32], calls.SIX + timedelta(seconds=1810)),
    )
    catch_up(world)
    client = world.browser()

    def found(one: Recording) -> list[dict]:
        rows = world.pg.execute(
            """SELECT e.event_key,r.uid FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
            WHERE r.uid=%s ORDER BY e.t""",
            (one.source["uid"][:32],),
        )
        return [_read(client, {"key": key, "recording": recording.hex}) for key, recording in rows]

    pair, *misses, control = found(first)
    assert (pair["receptions"], pair["transmissions"], pair["reason"]) == (2, 1, "words")
    assert pair["recordings"] == 2
    assert pair["covered_seconds"] == 5400
    left, right = pair["items"]
    assert left["key"] == right["key"] and left["recording"] != right["recording"]
    _choose(client, pair["items"], {"key": right["key"], "recording": right["recording"]})
    assert [row["preferred"] for row in _read(client, left)["items"]] == [False, True]
    assert [row["items"] for row in misses] == [[], [], [], []]
    assert control["raw"] and control["transmissions"] is None
    distant = found(other)[0]
    assert distant["items"] == [] and distant["covered_seconds"] == 3600
    remove(world, "second")
    catch_up(world)
    stale = next(item for item in pair["items"] if item["recording"] == first.source["uid"][:32])
    previous = [{"key": row["key"], "recording": row["recording"]} for row in pair["items"]]
    response = client.post(_url(stale), json={"items": previous, "choice": "separate"})
    assert response.status_code == 409 and response.json()["error"]["code"] == "changed_copies"
    assert found(first)[0]["items"] == []


def test_late_transcripts_change_reception_matches(world: World) -> None:
    refs = []
    for index, name in enumerate(("first", "second")):
        recording = Recording(name, f"EX-Receiver-{index}", calls.SIX, calls.CHANNEL)
        recording.add("calls", "dmr", **calls.lamp(5 + index / 50, name))
        load(world, recording)
        refs.append(
            {"key": keys(world)[f"ex-lamp-{name}.mp3"], "recording": recording.source["uid"][:32]}
        )
    first, second = refs
    client = world.browser()

    def say(item: dict, text: str) -> None:
        world.pg.execute(
            """INSERT INTO radio.transcript(event_key,model,version,state,text,attempts,
            priority,settings,run_started,source,digest)
            VALUES(%s,'model-a','1','done',%s,1,1,'{}',now(),'example','example')
            ON CONFLICT(event_key,model) DO UPDATE SET text=excluded.text""",
            (item["key"], text),
        )

    def follow() -> None:
        on(world, search_items.transcripts)
        catch_up(world)

    def matches() -> set[tuple[str, str]]:
        return {(row["key"], row["recording"]) for row in _read(client, second)["items"]}

    phrase = "carry the paper lantern"
    say(first, phrase)
    catch_up(world)
    assert matches() == set()

    say(second, phrase)
    follow()
    expected = {(item["key"], item["recording"]) for item in refs}
    assert matches() == expected, "late transcript did not link both recordings"
    assert _read(client, second)["reason"] == "words"

    # A search edit can read the new words before the transcript follower runs.
    revised = "fold the paper boat"
    say(second, revised)
    change(client, "favourite", True, second["key"])
    follow_edits(world)
    follow()
    assert matches() == set()

    say(first, revised)
    follow()
    assert matches() == expected
    world.pg.execute("DELETE FROM radio.transcript WHERE event_key=%s", (second["key"],))
    follow()
    assert matches() == set()

    # A quiet tick must not rewrite either recording after the removal was read.
    def versions() -> list[tuple]:
        return world.pg.execute(
            "SELECT recording,at FROM viewer_derived.loaded WHERE step='receptions' ORDER BY recording"
        ).fetchall()

    settled = versions()
    follow()
    assert versions() == settled and matches() == set()


def test_a_chain_of_repeats_is_not_a_match(world: World) -> None:
    for n in range(3):
        recording = Recording(f"repeat-{n}", "EX-A", calls.SIX, calls.CHANNEL)
        recording.heard("dmr", 5 + 0.08 * n, decoded={"text": "repeat"})
        load(world, recording)
    catch_up(world)
    client = world.browser()
    for _, key, recording in world.texts():
        answer = _read(client, {"key": key, "recording": recording.replace("-", "")})
        assert answer["items"] == []


def test_three_tunings_of_one_reception(world: World) -> None:
    made = calls.tuned()
    load(world, made)
    group(world)
    catch_up(world)
    client = world.browser()
    names = keys(world)
    weak = {"key": names["ex-tuned-first-0.mp3"], "recording": made.source["uid"][:32]}
    found = _read(client, weak)
    assert (found["receptions"], found["transmissions"], found["recordings"]) == (1, 1, 1)
    items = found["items"]
    assert sorted(
        (r["freq_hz"] - made.centre, r["snr_db"], r["seconds"], r["preferred"]) for r in items
    ) == [(0, 9, 4, False), (400, 21, 4, True), (900, 12, 4, False)]
    _choose(client, items, weak)
    assert [r["key"] for r in _read(client, weak)["items"] if r["preferred"]] == [weak["key"]]
    _choose(client, items, "separate")
    apart = _read(client, weak)
    assert (apart["receptions"], apart["transmissions"], apart["recordings"]) == (3, 3, 1)
    assert not any(r["preferred"] for r in apart["items"])
    _choose(client, items, "reset")
    assert _read(client, weak)["items"] == items


def test_known_copy_and_choice_survive_regrouping(world: World) -> None:
    for recording in calls.recordings():
        load(world, recording)
    catch_up(world)
    client = world.browser()
    key = keys(world)["ex-lamp-two.mp3"]
    # Before the loader has grouped them, only the sender and sound lengths agree.
    ungrouped = ask(client, key)["calls"][0]
    assert _read(client, ungrouped)["reason"] == "sound"
    group(world)
    original = ask(client, key)
    copy = next(row for row in original["calls"] if row["copy_of"])
    pair = _read(client, copy)
    assert pair["reason"] == "known"
    _choose(client, pair["items"], {"key": key, "recording": "0" * 32}, 400)
    _choose(client, pair["items"], {"key": copy["key"], "recording": copy["recording"]})
    group(world)
    after = ask(world.browser(), key)
    assert [x["key"] for x in after["calls"]] == [x["key"] for x in original["calls"]]
    assert [x["copy_of"] for x in after["calls"] if x["copy_of"]] == [copy["key"]]
    _choose(client, pair["items"], "separate")
    assert ask(client, key)["copies"] == 0
    _choose(client, pair["items"], "reset")
    assert ask(client, key) == original


def test_message_links_in_both_files(exports: Exports) -> None:
    catch_up(exports.world)
    items = exports.items(
        "EXISTS(SELECT FROM radio.document d WHERE d.event_id=e.id AND d.text='Heard twice 0')"
    )
    pair = _read(exports.client, items[0])
    assert pair["reason"] == "words" and pair["transmissions"] == 1
    _choose(exports.client, pair["items"], items[1])
    rows = json.loads(exports.write("json", items))["items"]
    expected = [
        one | {"preferred": one == items[1], "match": "chosen"}
        for one in sorted(items, key=lambda one: (one["key"], one["recording"]))
    ]
    assert [row["links"]["receptions"] for row in rows] == [expected, expected]
    assert [json.loads(row["links.receptions"]) for row in table(exports.write("csv", items))] == [
        expected,
        expected,
    ]
    _choose(exports.client, pair["items"], "separate")
    assert _read(exports.world.browser(), items[1])["transmissions"] == 2
    assert [
        row["links"]["receptions"] for row in json.loads(exports.write("json", items))["items"]
    ] == [None, None]
