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
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.media.signal import Signals
from tests.viewer import data, secret
from tests.viewer.data import servers
from tests.viewer.test_edits import World, change, nine, world
from tests.viewer.test_files import SOUND, STORED, Shop, shop
from tests.viewer.test_media_catalogue import (
    BUSY,
    CENTRE,
    FAINT,
    PLAN,
    SECRET,
    WIDE,
    Made,
    message,
    shelf,
)
from tests.viewer.test_refresh import catch_up, faint, frames_for_many, load
from tests.viewer.test_search import everything, extra, made_world, transcribe
from tests.viewer.test_signal import HIDDEN, Bench, Cut, bench

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["bench", "shelf", "shop", "world"]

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


def spare() -> data.Recording:
    """Words, bytes and names of files at the places where a correction can ask for them."""
    made = data.Recording("spare", "EX-Receiver-5", NOON, 171_000_000)
    made.heard(
        "example",
        1,
        decoded={
            "text": "The other odd one",
            "notes": {"text": ["a green umbrella"], "kept": 1, "from": "/invented/recordings/spare.iq"},
            "where": {"kept": 2, "inside": ["spare.iq"]},
            "data_hex": "6c616d70",
            "count": 3,
        },
    )  # fmt: skip
    return made


@pytest.fixture(scope="module")
def full(tmp_path_factory: pytest.TempPathFactory) -> Iterator[World]:
    if os.getenv("TEST_PARADEDB") != "1":
        pytest.skip("set TEST_PARADEDB=1 with Docker and the search extra")
    folder = tmp_path_factory.mktemp("items")
    folder.chmod(0o700)
    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
        made = made_world(folder, pg, dsn)
        for recording in (*data.recordings(), faint(), frames_for_many(), extra(), odd(), spare()):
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
                    hidden = isinstance(one, str) and ("/invented" in one or one == "spare.iq")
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
        "spectrum": "not_available",  # it has no samples, and this viewer has no folder for it
        "pictures": "never",
    }


@pytest.mark.parametrize("kind", secret.KINDS)
def test_an_encrypted_item_with_every_field(world: World, kind: str) -> None:
    """An earlier load left content in every place. The panel shows only what is open to all."""
    recording = data.Recording("one", "EX-1", NOON, 100_000_000)
    recording.heard("example", 1, decoded={"text": "SAID", "source": "EX-1"})
    load(world, recording)
    [(key,)] = world.pg.execute("SELECT event_key FROM radio.event").fetchall()
    secret.fill(world.pg, key, kind)
    client = world.browser()
    change(client, "correction", "SAID by the owner", key, subject="something_new")
    found = client.get(f"/api/v1/items/{key}").json()
    shown = secret.told(found)
    secret.check(shown, json.dumps(found))
    assert found["encrypted"] and told(found["call"])["status"] == "encrypted"
    assert not any(found[name] for name in ("readings", "position", "texts", "transcripts", "raw"))
    for name in ("algorithm", "manufacturer", "blocks", "service_options"):
        assert f"<top {name}>" in shown, name
    # What is withheld is named, with the reason.
    hidden = {part["name"]: part["hidden"] for part in leaves(found) if "hidden" in part}
    assert hidden["something_new"] == "The content of an encrypted item is not shown."
    assert hidden["frame_hex"] == "Bytes of an encrypted item are not shown."


def test_frame_spans_describe_the_stored_frame(world: World) -> None:
    frame = bytes([0x04, 0x11, 0x22, 0x33, 0x31, 0x08, 0x02, 0xAA, 0xBB, 0x00])
    recording = data.Recording("spans", "EX-1", NOON, 100_000_000)
    recording.heard("ramses2", 1, decoded={"frame_hex": frame.hex()})
    load(world, recording)
    client = world.browser()
    [(key,)] = world.pg.execute("SELECT event_key FROM radio.event").fetchall()
    found = client.get(f"/api/v1/items/{key}").json()
    assert found["raw"] == frame.hex()
    assert [(one["start"], one["end"], one["name"], one["label"]) for one in found["spans"]] == [
        (0, 1, "header", "Header"),
        (1, 4, "address_0", "Address 1"),
        (4, 6, "opcode", "Opcode"),
        (6, 7, "length", "Body length"),
        (7, 9, "body", "Payload"),
        (9, 10, "checksum", "Checksum"),
    ]
    world.pg.execute("UPDATE radio.event SET encrypted=true WHERE event_key=%s", (key,))
    encrypted = client.get(f"/api/v1/items/{key}").json()
    assert encrypted["raw"] is None and encrypted["spans"] == []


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


@pytest.fixture
def uncorrected(full: World) -> Iterator[str]:
    """The item of spare(), clear and without a correction before and after the test."""
    key = pick(full, "d.text='The other odd one'")
    yield key
    full.pg.execute("DELETE FROM viewer.edit WHERE kind='correction'")
    full.pg.execute("UPDATE radio.event SET encrypted=false WHERE event_key=%s", (key,))


@pytest.mark.parametrize(
    ("field", "encrypted", "secret"),
    [
        ("text", True, "The other odd one"),
        ("notes.text", True, "a green umbrella"),
        ("data_hex", True, "6c616d70"),
        ("notes", False, "spare.iq"),
        ("where", False, "spare.iq"),
    ],
)
def test_an_original_is_no_way_round(
    full: World, client: Any, uncorrected: str, field: str, encrypted: bool, secret: str
) -> None:
    """The new value is harmless, so only the original can give the secret away."""
    change(client, "correction", 1, uncorrected, subject=field)
    full.pg.execute(
        "UPDATE radio.event SET encrypted=%s WHERE event_key=%s", (encrypted, uncorrected)
    )
    [one] = client.get(f"/api/v1/items/{uncorrected}").json()["corrections"]
    assert secret not in json.dumps(one["original"])
    assert '"hidden": ' in json.dumps(one["original"])


def test_a_correction_hides_what_its_field_hides(
    full: World, client: Any, uncorrected: str
) -> None:
    """An earlier load left words, bytes and names of files. No way through the reply shows them."""
    key = uncorrected
    values = {
        "text": "a corrected umbrella",
        "field.decoded.notes": {"text": ["an umbrella"], "kept": 5, "from": "see spare.iq"},
        "notes.text": ["one more umbrella"],
        "frame_hex": "756d6272656c6c61",
        "field.file": "spare.iq",
        "where": {"spare.iq": 1, "kept": "/invented/recordings/spare.iq"},
        "count": 4,
    }
    for field, value in values.items():
        change(client, "correction", value, key, subject=field)

    def rows() -> dict[str, tuple[Any, Any]]:
        found = get(client, key)
        assert "spare.iq" not in json.dumps(found)
        return {one["field"]: (one["original"], one["corrected"]) for one in found["corrections"]}

    file = {"hidden": "It names a stored file."}
    words = {"hidden": "The content of an encrypted item is not shown."}
    clear = rows()
    assert clear["text"] == ("The other odd one", "a corrected umbrella")
    assert clear["field.decoded.notes"] == (
        {"text": ["a green umbrella"], "kept": 1, "from": file},
        {"text": ["an umbrella"], "kept": 5, "from": file},
    )
    assert clear["where"] == (
        {"kept": 2, "inside": [file]},
        {"hidden": file, "kept": file},
    )
    assert clear["field.file"] == (None, file)
    assert clear["count"] == (3, 4)

    full.pg.execute("UPDATE radio.event SET encrypted=true WHERE event_key=%s", (key,))
    found = json.dumps(get(client, key))
    for word in ("umbrella", "The other odd one", "756d6272656c6c61", "6c616d70"):
        assert word not in found, word
    kept = rows()
    assert kept["text"] == (words, words)
    # Nobody has said that these names are open, so all that is in them stays away.
    for field in ("field.decoded.notes", "notes.text", "count"):
        assert kept[field] == (words, words), field


def test_texts_that_name_a_file(full: World, client: Any) -> None:
    key = pick(full, "d.text='The other odd one'")
    say = """UPDATE radio.document SET text=%s
        WHERE event_id=(SELECT id FROM radio.event WHERE event_key=%s)"""
    full.pg.execute(say, ("read from spare.iq", key))
    try:
        found = get(client, key)
        assert "spare.iq" not in json.dumps(found)
        assert found["texts"][0]["hidden"] == "It names a stored file."
    finally:
        full.pg.execute(say, ("The other odd one", key))


def test_a_failed_transcript_names_no_file(full: World, client: Any) -> None:
    key = pick(full, "e.kind='call' AND NOT e.encrypted AND r.radio='EX-Receiver-1'")
    transcribe(full, key, "model-c", "")
    fail = "UPDATE radio.transcript SET state='failed',text=NULL,failure=%s WHERE model='model-c'"
    full.pg.execute(fail, ("cannot open /invented/audio/other.mp3",))
    [one] = [one for one in get(client, key)["transcripts"] if one["model"] == "model-c"]
    assert one["failure"] == "It names a stored file."
    full.pg.execute("DELETE FROM radio.transcript WHERE model='model-c'")


def test_every_transcript_is_shown_apart(full: World, client: Any) -> None:
    key = pick(full, "e.kind='call' AND NOT e.encrypted AND r.radio='EX-Receiver-1'")
    transcribe(full, key, "model-a", "bring the lantern")
    transcribe(full, key, "model-b", "ring the lantern")
    said = {one["model"]: one["text"] for one in get(client, key)["transcripts"]}
    assert said == {"model-a": "bring the lantern", "model-b": "ring the lantern"}
    made = change(client, "correction", "carry the lantern", key, subject="transcript")
    [saved] = [r for r in get(client, key)["corrections"] if r["field"] == "transcript"]
    assert (saved["original"], saved["corrected"]) == ("bring the lantern", "carry the lantern")
    # What an earlier loader left there stays away from an item that is encrypted now.
    change_it = "UPDATE radio.event SET encrypted=%s,raw=%s WHERE event_key=%s"
    full.pg.execute(change_it, (True, b"lantern", key))
    try:
        found = get(client, key)
        assert "lantern" not in json.dumps(found) and found["raw"] is None
        assert get(client, key, "/media")["bytes"]["state"] == "left_out"
    finally:
        full.pg.execute(change_it, (False, None, key))
    reply = client.post(f"/api/v1/changes/{made['id']}/undo", json={})
    assert reply.status_code == 200
    result = get(client, key)
    assert all(r["field"] != "transcript" for r in result["corrections"])
    assert {one["model"]: one["text"] for one in result["transcripts"]} == said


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
        """UPDATE radio.event e SET uid=left(%s,32)::uuid,event_key_bytes=decode(%s,'hex') FROM radio.recording r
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


def told_of(bench: Bench, hz: int, second: int, status: int = 200) -> dict[str, Any]:
    reply = bench.of("media", hz, second, status=status).json()
    for name in ("samples", "spectrum") if status == 200 else ():
        assert reply[name]["state"] == "available" or reply[name]["message"].endswith(".")
    return reply


def states(bench: Bench, hz: int, second: int = 20) -> tuple[str, str]:
    reply = told_of(bench, hz, second)
    return reply["samples"]["state"], reply["spectrum"]["state"]


def test_the_state_of_clips_and_spectrum(bench: Bench) -> None:
    unknown = {"duration_s": 0.5, "snr_db": 25.0}
    bench.load(
        message(20),
        message(20, BUSY),
        message(50),
        ("faint", "observations", "unknown", FAINT, 20, unknown),
        ("out", "observations", "unknown", WIDE, 20, unknown),
        ("secret", "calls", "dmr", SECRET, 40, HIDDEN),
    )
    assert states(bench, CENTRE) == ("waiting", "waiting")
    assert states(bench, SECRET, 40) == ("left_out", "waiting")
    folder = bench.set(
        cut := Cut(19, 3),
        skipped=(
            ("message", "example", BUSY, "busy channel: outside the kept sample", 7),
            ("observation", "unknown", FAINT, "under 9 dB over noise", 3),
            ("observation", "unknown", WIDE, "digital TV band: spectrum only", 1),
            ("call", "dmr", SECRET, "encrypted", 1),
        ),
    )
    samples = told_of(bench, CENTRE, 20)["samples"]
    [clip] = samples["clips"]
    assert clip == bench.of("clips", CENTRE, 20).json()["clips"][0]
    # The name that the panel uses gives this very clip.
    assert len(bench.of("clip.sigmf-data", CENTRE, 20, clip=clip["clip"]).content) == clip["bytes"]
    assert states(bench, CENTRE) == ("available", "available")
    assert states(bench, CENTRE, 50) == ("not_kept", "available")
    assert states(bench, BUSY) == ("not_kept", "available")
    assert states(bench, FAINT) == ("not_kept", "available")
    assert states(bench, WIDE) == ("left_out", "available")
    assert states(bench, SECRET, 40) == ("left_out", "available")
    assert "encrypted" in told_of(bench, SECRET, 40)["samples"]["message"]

    # The files go and change, and then the whole folder is away.
    path = folder / "clips" / f"{cut.key}.sigmf-data.zst"
    stored = path.read_bytes()
    path.write_bytes(stored + b"more")
    bench.look()
    assert states(bench, CENTRE) == ("damaged", "available")
    path.unlink()
    bench.look()
    assert states(bench, CENTRE) == ("missing", "available")
    path.write_bytes(stored)
    bench.look()
    assert states(bench, CENTRE) == ("available", "available")
    away = bench.root.with_name("away")
    bench.root.rename(away)
    assert states(bench, CENTRE) == ("offline", "offline")
    away.rename(bench.root)
    (folder / "spectrum" / "tiles.bin").unlink()
    bench.look()
    assert states(bench, CENTRE) == ("available", "missing")
    bench.root.rename(bench.root.with_name("away"))
    assert states(bench, CENTRE) == ("offline", "missing")
    bench.world.pg.execute("DELETE FROM radio.event")
    assert told_of(bench, CENTRE, 20, 404)["error"]["code"] == "no_item"


def test_clips_that_can_no_longer_be_made(bench: Bench) -> None:
    bench.load(message(20))
    (bench.root / "removed.json").write_text(json.dumps({PLAN: [1]}))
    assert bench.read()
    assert states(bench, CENTRE) == ("removed", "removed")
    reply = told_of(bench, CENTRE, 20)
    assert "no clip" in reply["samples"]["message"]
    assert "no spectrum" in reply["spectrum"]["message"]


def test_a_clip_beside_an_encrypted_call_is_not_offered(bench: Bench) -> None:
    """The clip is wide, so the call in it is not on the channel of the message."""
    bench.load(message(20), ("secret", "calls", "dmr", SECRET, 20, HIDDEN))
    bench.set(Cut(19, 3, width=40_000.0, rate=48_000))
    samples = told_of(bench, CENTRE, 20)["samples"]
    assert samples["state"] == "left_out" and "clips" not in samples


def test_a_busy_viewer_does_not_hide_the_rest(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench.load(message(20))
    bench.set(Made(19, 3))

    async def busy(*_: Any) -> None:
        raise Problem("signal_busy", "Try again.", 503, retry=True)

    monkeypatch.setattr(Signals, "clips", busy)
    assert states(bench, CENTRE) == ("unknown", "available")
