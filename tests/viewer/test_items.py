"""The details of one item, through HTTP and a real database. All rows are invented."""

from __future__ import annotations

import json
import os
import struct
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from airsweeper.viewer.api import items as api
from tests.viewer import data
from tests.viewer.data import servers
from tests.viewer.test_edits import World, change, nine, world
from tests.viewer.test_files import SOUND, STORED, Shop, shop
from tests.viewer.test_refresh import catch_up, faint, frames_for_many, load
from tests.viewer.test_search import everything, extra, made_world, transcribe

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["shop", "world"]

NOON = datetime(2025, 10, 28, 12, tzinfo=UTC)
PRIVATE = ("/invented", ".iq", ".mp3", ".db")


def odd() -> data.Recording:
    """Fields that repeat a column in another form, that differ from it, or that are easy to lose."""
    made = data.Recording("odd", "EX-Receiver-4", NOON, 170_000_000)
    made.heard(
        "example",
        1,
        snr_db=12.3,
        timing="window",
        duration_s=2.0,
        parties=[{"scheme": "example", "value": "EX-501", "role": "sender"}],
        measurements=[{"name": "temperature_C", "value": 21.5, "unit": "°C"}],
        decoded={
            "text": "The odd one",
            "source": "EX-501",
            "destination": "EX-502",
            "temperature_C": 21.5,
            "snr_db": 9.0,
            "time_window_s": 2.0,
            "time_basis": "range",
            "corrected_bits": 2,
            "certainty": "uncertain",
            "alternatives": [{"text": "The old one", "score": 0.5}],
            "crc": "ab12",
            "header": {"length": 12, "flags": {"last": False}, "ports": [7, 9]},
            "empty": None,
            "nothing": [],
            "zero": 0,
            "tiny": 1e-07,
            "quote": 'say "hello" now',
            "where": "/invented/recordings/odd.iq",
            "words": "two words",
        },
    )
    made.add(
        "calls", "dmr", 5, slot=2, code="CC 7", source="EX-503", talkgroup="EX-TG5", seconds=None,
        encrypted="yes", status="encrypted", time_basis="range", text="must stay away",
    )  # fmt: skip
    made.heard("example", 9, False, decoded={"text": "Not certain", "variant": "one"})
    return made


@pytest.fixture(scope="module")
def full(tmp_path_factory: pytest.TempPathFactory) -> Iterator[World]:
    if os.getenv("TEST_PARADEDB") != "1":
        pytest.skip("set TEST_PARADEDB=1 with Docker and the search extra")
    folder = tmp_path_factory.mktemp("items")
    folder.chmod(0o700)
    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
        made = made_world(folder, pg, dsn)
        for recording in (*data.recordings(), faint(), frames_for_many(), extra(), odd()):
            load(made, recording)
        catch_up(made)
        yield made
        for client in made.clients:
            client.__exit__(None, None, None)


@pytest.fixture(scope="module")
def client(full: World) -> Any:
    return full.browser()


def get(client: Any, key: str, more: str = "", status: int = 200, **params: str) -> dict[str, Any]:
    reply = client.get(f"/api/v1/items/{key}{more}", params=params)
    assert reply.status_code == status, reply.text
    for private in PRIVATE:
        assert private not in reply.text, private
    return reply.json()


def pick(world: World, where: str) -> str:
    [(key,)] = world.pg.execute(
        f"""SELECT e.event_key FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
        JOIN radio.protocol p ON p.id=e.protocol_id LEFT JOIN radio.document d ON d.event_id=e.id
        WHERE {where} ORDER BY e.t,e.uid LIMIT 1"""
    ).fetchall()
    return key


def leaves(value: Any) -> Iterator[dict[str, Any]]:
    """Every part of a reply that has a value of its own."""
    if isinstance(value, list):
        for one in value:
            yield from leaves(one)
    elif isinstance(value, dict):
        if "label" in value and ("value" in value or "hidden" in value):
            yield value
        else:
            for one in value.values():
                yield from leaves(one)


def told(parts: list[dict[str, Any]]) -> dict[str, Any]:
    """Name and value. Two parts of one name would hide each other, so that is an error."""
    names = [part["name"] for part in parts]
    assert len(names) == len(set(names)), names
    return {
        p["name"]: told(p["parts"]) if "parts" in p else p.get("value", "hidden") for p in parts
    }


def test_each_value_is_there_once(full: World, client: Any) -> None:
    """Written by hand from odd(), so it shares nothing with the code that joins."""
    found = get(client, pick(full, "d.text='The odd one'"))
    assert (found["kind"], found["type"], found["encrypted"]) == ("message", "Example", False)
    assert found["texts"] == [{"part": "message", "text": "The odd one"}]
    assert [(one["role"], one["value"]) for one in found["identities"]] == [("sender", "EX-501")]
    assert told(found["readings"]) == {"temperature_C": 21.5}
    assert told(found["heard"]) == {
        "t": "2025-10-28T12:00:01.000000Z",
        "seconds": None,
        "window": 2.0,
        "freq_hz": 170_000_000,
        "snr_db": 12.3,
        "radio": "EX-Receiver-4",
        "frame_type": "messages",
    }
    assert {name: told(parts) for name, parts in found["checks"].items()} == {
        "payload": {"checked": "passed", "check": "example", "crc": "ab12"},
        "corrected": {"corrected_bits": 2},
        "certainty": {"certainty": "uncertain"},
        "other": {"alternatives": {"1": {"text": "The old one", "score": 0.5}}},
    }
    # The strength inside the decoder's fields is another one, so both are shown.
    assert told(found["fields"]) == {
        "destination": "EX-502",
        "snr_db": 9.0,
        "header": {"length": 12, "flags": {"last": False}, "ports": {"1": 7, "2": 9}},
        "zero": 0,
        "tiny": 1e-07,
        "quote": 'say "hello" now',
        "where": "hidden",
        "words": "two words",
    }
    source = told(found["source"])
    assert {name: source[name] for name in ("sample_start", "time_basis", "type", "decoder")} == {
        "sample_start": data.RATE,
        "time_basis": "range",
        "type": "example",
        "decoder": "example-example",
    }
    assert "setup" not in source and found["raw"] is None


def _said(value: Any, shown: list[Any]) -> bool:
    """Whether this value is among the shown ones, in any of the forms that a decoder uses."""
    if isinstance(value, bool):
        return any(one in (value, "passed" if value else "failed") for one in shown)
    for one in shown:
        if str(one) == str(value) or f"CC {one}" == str(value):
            return True
        try:
            if struct.pack("f", float(one)) == struct.pack("f", float(value)):
                return True
        except TypeError, ValueError, OverflowError:
            pass
        try:
            if datetime.fromisoformat(one) == datetime.fromisoformat(value):
                return True
        except TypeError, ValueError:
            pass
    return False


def _stored(value: Any) -> Iterator[Any]:
    if isinstance(value, dict | list):
        for one in value.values() if isinstance(value, dict) else value:
            yield from _stored(one)
    elif value is not None and value != "":
        yield value


def test_no_value_of_any_item_is_missing(full: World, client: Any) -> None:
    """One item of every type, kind, frame type and set of fields that the invented data has."""
    rows = full.pg.execute(
        """SELECT DISTINCT ON (e.protocol_id,e.kind,e.checked,e.encrypted,e.frame_type,names)
            e.event_key,r.uid,e.fields FROM radio.event e
        JOIN radio.recording r ON r.id=e.recording_id
        CROSS JOIN LATERAL (SELECT concat((SELECT string_agg(k,',' ORDER BY k)
                FROM jsonb_object_keys(e.fields) k),'|',(SELECT string_agg(k,',' ORDER BY k)
                FROM jsonb_object_keys(e.fields->'decoded') k)) names) n"""
    ).fetchall()
    assert len(rows) > 25
    for key, uid, fields in rows:
        found = get(client, key, recording=uid.hex)
        shown = [part["value"] for part in leaves(found) if "value" in part]
        shown += [one["value"] for one in found["identities"]]
        shown += [one["scheme"] for one in found["identities"]]
        shown += [one["role"] for one in found["identities"]]
        shown += [one["text"] for one in found["texts"]]
        shown += [
            part[more] for part in found["readings"] for more in ("name", "unit") if more in part
        ]
        shown += [found["raw"], found["encrypted"], "yes" if found["encrypted"] else "no"]
        internal = {"file", "recording"} | ({"text"} if found["encrypted"] else set())
        for level in (fields or {}, (fields or {}).get("decoded", {})):
            for name, value in level.items():
                if name == "decoded" or name in internal:
                    continue
                for one in _stored(value):
                    hidden = isinstance(one, str) and "/invented" in one
                    # The time basis "range" says the same.
                    hidden |= (name, one) == ("timing", "window") and "range" in shown
                    assert hidden or _said(one, shown), (found["type"], name, one)


def test_every_filter_that_is_offered_finds_its_item(full: World, client: Any) -> None:
    keys = [
        pick(full, where)
        for where in (
            "d.text='The odd one'",
            "d.text='Not certain'",
            "e.encrypted AND r.radio='EX-Receiver-4'",
            "e.kind='signal'",
            "e.kind='signal' AND EXISTS(SELECT FROM radio.signal_shape s WHERE s.event_id=e.id AND group_id IS NOT NULL)",
            "e.kind='call' AND e.seconds>0 AND r.radio='EX-Receiver-3'",
            "e.kind='frame' AND e.raw IS NOT NULL",
            "e.kind='frame' AND e.fields->'decoded'->'opcode'='[4, 5]'",
            "e.kind='frame' AND e.fields->'decoded'->'opcode'='4.5'",
            "p.name='aprs'",
            "p.name='example-sensor'",
        )
    ]
    offered = set()
    for key in keys:
        found = get(client, key)
        for part in [*leaves(found), *found["identities"]]:
            if text := part.get("find"):
                offered.add("identity" if "role" in part else part["name"])
                known = {(one["key"], one["recording"]) for one in everything(client, q=text)}
                assert (key, found["recording"]) in known, text
    assert offered >= {
        "length", "last", "1", "opcode", "zero", "words", "checked", "type", "decoder", "version",
        "recording", "radio", "freq_hz", "frame_type", "slot", "colour", "status", "modulation",
        "signal_group", "symbol_rate", "corrected_bits", "certainty", "identity",
    }  # fmt: skip
    odd_one = get(client, keys[0])["fields"]
    without = {part["name"] for part in leaves(odd_one) if "find" not in part}
    assert without == {"tiny", "quote", "where"}


def test_an_encrypted_call(full: World, client: Any) -> None:
    key = pick(full, "e.encrypted AND r.radio='EX-Receiver-4'")
    found = get(client, key)
    assert found["encrypted"] and "encrypted" in found["reason"] and "call" in found["reason"]
    assert {one["value"] for one in found["identities"]} == {"EX-503", "EX-TG5"}
    assert told(found["call"]) == {"status": "encrypted", "slot": 2, "colour": 7}
    assert "must stay away" not in json.dumps(found)
    assert (found["texts"], found["transcripts"]) == ([], [])
    stored = get(client, key, "/media")
    assert {name: one["state"] for name, one in stored.items()} == {
        "audio": "left_out",
        "bytes": "left_out",
        "samples": "left_out",
        "spectrum": "left_out",
        "pictures": "never",
    }


def test_a_length_is_never_made_up(full: World, client: Any) -> None:
    def length(where: str) -> tuple[Any, bool]:
        found = {part["name"]: part for part in get(client, pick(full, where))["heard"]}
        return found["seconds"]["value"], "window" in found

    assert length("e.kind='call' AND e.seconds IS NULL AND NOT e.encrypted") == (None, False)
    assert length("d.text='The odd one'") == (None, True)
    assert length("e.kind='call' AND r.radio='EX-Receiver-3'") == (3, False)
    assert length(
        "e.kind='signal' AND r.name IS NULL" if False else "e.kind='signal' AND e.seconds=0.5"
    ) == (0.5, False)


def test_corrections_beside_the_original(full: World, client: Any) -> None:
    key = pick(full, "d.text='Not certain'")
    for field, value in (("text", "Quite certain"), ("variant", "two"), ("field.missing", 4)):
        change(client, "correction", value, key, subject=field)
    change(client, "name", "Bus depot", subject="example::EX-501", items=[])
    rows = [
        (one["field"], one["original"], one["corrected"]) for one in get(client, key)["corrections"]
    ]
    assert rows == [
        ("field.missing", None, 4),
        ("text", "Not certain", "Quite certain"),
        ("variant", "one", "two"),
    ]
    assert get(client, key)["texts"][0]["text"] == "Not certain"
    [who] = get(client, pick(full, "d.text='The odd one'"))["identities"]
    assert (who["name"], who["value"], who["find"]) == ("Bus depot", "EX-501", "id:example::EX-501")


def test_every_transcript_is_shown_apart(full: World, client: Any) -> None:
    key = pick(full, "e.kind='call' AND NOT e.encrypted AND r.radio='EX-Receiver-1'")
    transcribe(full, key, "model-a", "bring the lantern")
    transcribe(full, key, "model-b", "ring the lantern")
    said = {one["model"]: one["text"] for one in get(client, key)["transcripts"]}
    assert said == {"model-a": "bring the lantern", "model-b": "ring the lantern"}
    # What an earlier loader left there stays away from an item that is encrypted now.
    change_it = "UPDATE radio.event SET encrypted=%s,raw=%s WHERE event_key=%s"
    full.pg.execute(change_it, (True, b"lantern", key))
    try:
        found = get(client, key)
        assert "lantern" not in json.dumps(found) and found["raw"] is None
        assert get(client, key, "/media")["bytes"]["state"] == "left_out"
    finally:
        full.pg.execute(change_it, (False, None, key))


def test_a_transcript_of_an_earlier_release(full: World, client: Any) -> None:
    key = pick(full, "e.kind='call' AND NOT e.encrypted AND r.radio='EX-Receiver-3'")
    full.pg.execute(
        """INSERT INTO radio.document(event_id,part,t,freq_hz,text,text_hash)
        SELECT id,'transcript',t,freq_hz,'an old lantern',uid FROM radio.event WHERE event_key=%s""",
        (key,),
    )
    found = get(client, key)
    assert [one["text"] for one in found["transcripts"]] == ["an old lantern"]
    assert found["texts"] == []


def test_source(full: World, client: Any) -> None:
    found = get(client, pick(full, "d.text='The odd one'"))
    [run] = found["runs"]
    assert told(run)["program"] == "listen" and told(run)["result"] == "ok"
    assert len(told(run)["version"]) == 64
    assert "settings" not in told(run)
    key = found["key"]
    full.pg.execute(
        """UPDATE radio.recording SET setup='{"gain":20,"file":"/srv/example/a.cf32","agc":false}'
        WHERE radio='EX-Receiver-4'"""
    )
    assert told(get(client, key)["setup"]) == {"gain": 20, "agc": False}


def test_an_item_that_has_gone_moved_or_doubled(world: World) -> None:
    client = world.browser()
    keys = nine(world)
    change(client, "note", "kept", keys[1])
    moved = world.load("nine", *((f"invented {n}", n + 0.05) for n in range(9)), version="2")
    catch_up(world)
    change(client, "note", "later", moved["invented 1"], was="kept")
    old = get(client, keys[1])
    assert old["moved"] and old["key"] == moved["invented 1"]
    assert old["texts"][0]["text"] == "invented 1"
    assert get(client, keys[1][:32], "/media")["bytes"]["state"] == "never"
    assert not get(client, moved["invented 1"])["moved"]
    assert get(client, keys[2], status=404)["error"]["code"] == "no_item"  # nobody kept its place

    # The same key in two recordings.
    world.load("other", ("invented other", 1))
    [(other,)] = world.pg.execute("SELECT uid FROM radio.recording ORDER BY id DESC LIMIT 1")
    world.pg.execute("DROP INDEX radio.event_uid")
    key = moved["invented 3"]
    world.pg.execute(
        """UPDATE radio.event e SET uid=left(%s,32)::uuid,event_key=%s FROM radio.recording r
        WHERE r.id=e.recording_id AND r.uid=%s""",
        (key, key, other),
    )
    both = get(client, key)
    assert both["several"] and len(both["items"]) == 2 and "heard" not in both
    assert get(client, key, "/media", 409)["error"]["code"] == "several_items"
    texts = [
        get(client, key, recording=one["recording"])["texts"][0]["text"] for one in both["items"]
    ]
    assert sorted(texts) == ["invented 3", "invented other"]

    world.pg.execute("DELETE FROM radio.event")
    assert get(client, moved["invented 1"], status=404)["error"]["code"] == "no_item"
    assert get(client, keys[1], status=404)["error"]["code"] == "no_item"
    assert get(client, "x" * 64, status=400)["error"]["code"] == "bad_item"
    assert get(client, key, status=400, recording="../x")["error"]["code"] == "bad_recording"


def test_the_state_of_the_audio(shop: Shop) -> None:
    def state(key: str) -> str:
        reply = shop.http.get(f"/api/v1/items/{key}/media")
        shop.no_path(reply)
        audio = reply.json()["audio"]
        assert audio["state"] == "available" or audio["message"]
        return audio["state"]

    stored = shop.call(shop.sealed(1))
    assert state(stored) == "available"
    assert shop.http.get(f"/api/v1/items/{stored}/media").json()["audio"]["bytes"] == len(SOUND)
    assert state(shop.call(None)) == "never"
    assert state(shop.call(shop.sealed(2), "dab")) == "left_out"
    assert state(shop.call(f"{STORED}/none.mp3")) == "missing"
    assert state(shop.call("/invented-other/call.mp3")) == "missing"
    # The search copy alone, as on a viewer whose own tables are not made yet.
    reply = shop.http.get(f"/api/v1/items/{stored}")
    shop.no_path(reply)
    assert reply.json()["corrections"] == []
    (shop.base / "share").rename(shop.base / "away")
    assert state(stored) == "offline"


def test_a_busy_storage_is_waiting() -> None:
    assert {code for code, state in api._STATES.items() if state == "waiting"} == {
        "audio_busy",
        "storage_busy",
    }
