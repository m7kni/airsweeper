"""Exports against a disposable database, through HTTP and the worker. All rows are invented."""

from __future__ import annotations

import asyncio
import csv
import fcntl
import gc
import io
import json
import os
import re
import struct
import tempfile
import time
import tracemalloc
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from jsonschema import Draft202012Validator
from psycopg.rows import class_row
from starlette.testclient import TestClient

from airsweeper import listen_conversations, listen_search, listen_store
from airsweeper.config import load
from airsweeper.viewer import export, jobs
from airsweeper.viewer.db import Database
from airsweeper.viewer.edits import items as edits
from airsweeper.viewer.settings import resolve
from tests.viewer import data, secret
from tests.viewer.test_edits import World, change, digest, world
from tests.viewer.test_jobs import finished, start, until
from tests.viewer.test_search import catch_up

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["start", "world"]

PREFIX = "/invented"
DOCS = Path(__file__).parents[2] / "docs/viewer/export.md"


@dataclass
class Exports:
    """The invented evening with a folder for exports, and steps that a test can stop between."""

    world: World
    client: TestClient
    folder: Path
    worker: UUID

    def items(self, where: str = "true") -> list[dict[str, str]]:
        rows = self.world.pg.execute(
            f"""SELECT e.event_key,replace(r.uid::text,'-','') FROM radio.event e
            JOIN radio.recording r ON r.id=e.recording_id
            LEFT JOIN radio.protocol p ON p.id=e.protocol_id WHERE {where} ORDER BY e.t,e.uid"""
        )
        return [{"key": key, "recording": uid} for key, uid in rows]

    def ask(self, status: int = 202, **body: Any) -> dict[str, Any]:
        reply = self.client.post("/api/v1/exports", json=body)
        assert reply.status_code == status, reply.text
        return reply.json()

    def show(self, made: dict[str, Any]) -> dict[str, Any]:
        return self.client.get(f"/api/v1/exports/{made['id']}").json()

    def claim(self) -> UUID | None:
        return self.world.run(lambda conn: jobs.claim(conn, self.worker, "slow"))

    def step(self, made: dict[str, Any]) -> bool:
        number = UUID(made["id"])
        return self.world.run(lambda conn: jobs.step(conn, number, self.worker))

    def finish(self, made: dict[str, Any]) -> str:
        while self.step(made):
            pass
        found = self.show(made)
        assert found["state"] == "done", found
        reply = self.client.get(found["file"])
        assert reply.status_code == 200, reply.text
        assert len(reply.content) == found["bytes"]
        assert f'filename="{found["name"]}"' in reply.headers["content-disposition"]
        return reply.content.decode()

    def write(self, format_: str, items: list[dict[str, str]]) -> str:
        made = self.ask(format=format_, items=items)
        assert self.claim() == UUID(made["id"])
        return self.finish(made)

    def binary(self, format_: str, items: list[dict[str, str]]) -> tuple[bytes, dict[str, Any]]:
        made = self.ask(format=format_, items=items)
        assert self.claim() == UUID(made["id"])
        while self.step(made):
            pass
        found = self.show(made)
        assert found["state"] == "done", found
        reply = self.client.get(found["file"])
        assert reply.status_code == 200, reply.text
        assert len(reply.content) == found["bytes"]
        return reply.content, found

    def rows(self, where: str = "true") -> list[dict[str, Any]]:
        return json.loads(self.write("json", self.items(where)))["items"]

    def tidy(self) -> None:
        async def go() -> None:
            db = Database(self.world.settings.read_dsn, self.world.settings.edit_dsn)
            await db.open()
            try:
                await export.tidy(db)
            finally:
                await db.close()

        asyncio.run(go())


@pytest.fixture
def exports(world: World, monkeypatch: pytest.MonkeyPatch) -> Iterator[Exports]:
    copies = world.folder / "copies"
    copies.mkdir(mode=0o700)
    stores = world.folder / "stores"
    stores.mkdir(mode=0o700)
    for path in data.stores(stores):
        name = path.stem
        listen_search.sync(
            world.pg, path, owner=digest(f"owner {name}"), part="events", digest=digest(name)
        )
    with world.pg.transaction():
        listen_conversations.rebuild(world.pg, replica=True)
    world.pg.execute("""GRANT SELECT ON ALL TABLES IN SCHEMA radio TO example_read,example_edit""")
    with world.config.open("a") as config:
        config.write(f"copies='copies'\n[viewer.roots.audio]\nprefix='{PREFIX}'\nfolder='stores'\n")
    world.settings = resolve(load(world.config).viewer, world.folder)
    monkeypatch.setattr(jobs, "settings", world.settings)
    monkeypatch.setattr(export, "BATCH", 7)
    jobs.HANDLERS.setdefault(export.KIND, ("slow", export._export))
    yield Exports(world, world.browser(), copies / "exports", uuid4())


def table(text: str) -> list[dict[str, Any]]:
    """Read a CSV file as the guide says: no quotes and nothing is nothing, and one ' comes off."""
    found = list(csv.reader(io.StringIO(text, newline=""), quoting=csv.QUOTE_STRINGS))
    plain = lambda cell: cell[1:] if isinstance(cell, str) and cell[:1] == "'" else cell
    names = [plain(name) for name in found[0]]
    assert all(len(row) == len(names) for row in found)
    return [dict(zip(names, map(plain, row), strict=True)) for row in found[1:]]


def cells(row: dict[str, Any]) -> dict[str, Any]:
    """What the CSV must hold for a JSON row, worked out apart from the exporter."""
    found: dict[str, Any] = {}

    def walk(name: str, value: Any) -> None:
        if isinstance(value, dict):
            for key, one in value.items():
                step = key.replace("\\", "\\\\").replace(".", "\\.")
                walk(f"{name}.{step}" if name else step, one)
        elif value is not None:
            found[name] = value

    walk("", row)
    return found


def test_voice_profiles_are_never_exported(exports: Exports) -> None:
    from tests.viewer.data import voices

    pg = exports.world.pg
    voices.prepare(pg)
    pg.execute("GRANT SELECT ON radio.voice_profile,radio.voice_turn TO example_read,example_edit")
    item = exports.items(
        "e.kind='call' AND NOT e.encrypted AND EXISTS (SELECT FROM radio.conversation_members m WHERE m.call=e.id)"
    )[0]
    profiles = voices.seed(pg, item["key"])
    profile = next(number for (number,) in profiles if number)
    pg.execute("UPDATE radio.voice_profile SET name='Example violet' WHERE id=%s", (profile,))
    for fmt in ("csv", "json"):
        text = exports.write(fmt, [item])
        assert item["key"] in text
        assert all(
            value not in text
            for value in (
                str(profile),
                "Example violet",
                "exemplar",
                "voice_profile",
                "voice_turn",
                "[1,0,0,0,0,0,0,0",
            )
        )


def test_export_rows_include_protection_tier(exports: Exports) -> None:
    items = exports.items("e.kind='call'")[:8]
    whole = json.loads(exports.write("json", items))
    assert whole["items"]
    for row in whole["items"]:
        assert row.get("protection") in (
            "clear",
            "default_key",
            "obfuscated",
            "scrambled",
            "access_restricted",
            "encrypted",
        )
        assert (row["protection"] == "encrypted") == row["encrypted"]
        assert isinstance(row.get("header_only"), bool)


def test_csv_and_json_hold_the_same_rows(exports: Exports) -> None:
    items = exports.items()
    assert len(items) == 688
    whole = json.loads(exports.write("json", items))
    assert whole["export"]["items"] == len(whole["items"]) == len(items)
    assert {(row["key"], row["recording"]["uid"]) for row in whole["items"]} == {
        (one["key"], one["recording"]) for one in items
    }
    times = [row["time"] for row in whole["items"]]
    assert times == sorted(times, reverse=True)

    rows = table(exports.write("csv", items))
    assert tuple(rows[0])[: len(export.COLUMNS)] == export.COLUMNS
    assert len(rows) == len(items)
    for flat, row in zip(rows, whole["items"], strict=True):
        wanted = cells(row)
        for name, value in wanted.items():
            got = flat[name]
            if isinstance(value, bool):
                assert got == str(value).lower(), name
            elif isinstance(value, list):
                assert json.loads(got) == value, name
            else:
                # The reader makes every number a float. The file itself has all the digits.
                assert got == (value if isinstance(value, str) else float(value)), name
        more = {name for name, cell in flat.items() if cell is not None} - set(wanted)
        assert all(name.startswith("identities.") for name in more), more


def test_the_number_of_rows_is_the_number_of_a_frozen_search(exports: Exports) -> None:
    exports.world.pg.execute("GRANT SELECT ON ALL TABLES IN SCHEMA radio TO example_edit")
    catch_up(exports.world)
    client = exports.client
    marker = client.get("/api/v1/search", params={"q": "kettle"}).json()["marker"]
    body = {"q": "kettle", "zone": "UTC", "mode": "exact", "filter": {}, "marker": marker}
    fixed = client.post("/api/v1/search/freeze", json=body)
    assert fixed.status_code == 200, fixed.text
    count = fixed.json()["items"]
    made = exports.ask(format="csv", selection=fixed.json()["selection"])
    assert count == made["items"] > 10
    exports.claim()
    rows = table(exports.finish(made))
    assert len(rows) == count
    assert all("kettle" in row["texts.message"] for row in rows)


def test_a_track_can_be_rebuilt_from_the_file_alone(exports: Exports) -> None:
    rows = table(exports.write("csv", exports.items("p.name='aprs'")))
    track = sorted(rows, key=lambda row: row["position.time"])
    fixes = [
        (row["position.latitude"], row["position.longitude"], row["position.speed_kmh"])
        for row in track
    ]
    assert fixes == [(i / 100, -i / 100, i) for i in range(12)]
    assert [row["position.course_deg"] for row in track] == [i * 30 for i in range(12)]
    assert {row["position.altitude_m"] for row in track} == {0}
    assert {row["position.sender.value"] for row in track} == {"EX-120"}
    assert "position.format" in track[0]
    first, second = (datetime.fromisoformat(row["position.time"]) for row in track[:2])
    assert (second - first).total_seconds() == 200
    assert all(row["position.time"].endswith("Z") for row in track)


def test_each_row_says_what_it_is(exports: Exports) -> None:
    exports.world.pg.execute("UPDATE radio.position SET format='example'")
    change(exports.client, "name", "Example boat", subject="callsign::EX-120")
    (row,) = exports.rows(
        "e.event_key=(SELECT max(event_key) FROM radio.event JOIN radio.position ON event_id=id)"
    )
    assert re.fullmatch("[0-9a-f]{64}", row["key"])
    assert re.fullmatch("[0-9a-f]{32}", row["recording"]["uid"])
    assert (row["checked"], row["position"]["format"]) == ("passed", "example")
    sender = {
        "scheme": "callsign",
        "value": "EX-120",
        "id": "callsign::EX-120",
        "name": "Example boat",
    }
    (who,) = row["identities"]
    assert who.items() >= (sender | {"role": "sender"}).items()
    assert row["position"]["sender"] == sender
    base = "http://localhost/api/v1/"
    assert (
        row["links"]["clips"]
        == f"{base}items/{row['key']}/clips?recording={row['recording']['uid']}"
    )
    assert row["links"]["item"].startswith("http://localhost/#/search?")
    assert row["links"]["audio"] is None
    calls = exports.rows("p.name='dmr' AND e.kind='call'")
    assert sum(bool(call["links"]["audio"]) for call in calls) == 99
    heat = exports.rows("p.name='example-sensor'")
    assert {one["measurements"]["temperature"]["unit"] for one in heat} == {"C"}
    assert isinstance(heat[0]["measurements"]["temperature"]["value"], int | float)


def test_original_and_corrected_are_apart(exports: Exports) -> None:
    (one,) = exports.items(
        "e.event_key=(SELECT max(event_key) FROM radio.document JOIN radio.event e ON e.id=event_id)"
    )
    before = json.loads(exports.write("json", [one]))["items"][0]
    said = before["texts"]["message"]
    change(exports.client, "correction", "What it really said", one["key"], subject="text")
    after = json.loads(exports.write("json", [one]))["items"][0]
    assert after["texts"] == before["texts"]
    fixed = after["corrections"]["text"]
    assert (fixed["original"], fixed["corrected"]) == (said, "What it really said")
    (row,) = table(exports.write("csv", [one]))
    assert row["corrections.text.original"] == said
    assert row["corrections.text.corrected"] == "What it really said"


@pytest.mark.parametrize(
    "text",
    [
        *("=1+1", "+1", "-1", "@SUM(A1)", "'quoted", " =1+1", "\t=1", "\r=1", "\n=1"),
        *("\N{FULLWIDTH EQUALS SIGN}1", "|x", "%x", "\N{NO-BREAK SPACE}=1"),
    ],
)
def test_a_cell_that_begins_like_a_formula(text: str) -> None:
    assert export.safe(text) == "'" + text


def test_other_cells_stay_as_they_are() -> None:
    assert [export.safe(x) for x in ("a=1", "", -5, -0.5, None)] == ["a=1", "", -5, -0.5, None]


def test_formulas_in_values_and_in_column_names(exports: Exports) -> None:
    (one,) = exports.items(
        "e.event_key=(SELECT min(event_key) FROM radio.event JOIN radio.position ON event_id=id)"
    )
    evil = '=HYPERLINK("http://example.invalid","x")'
    exports.world.pg.execute(
        "UPDATE radio.event SET fields=%s WHERE event_key=%s",
        (
            json.dumps({"note": evil, "a.b": {"=x": "-2"}, "low": -2, "empty": "", "list": [evil]}),
            one["key"],
        ),
    )
    change(exports.client, "tag", True, one["key"], tag="=tag")
    text = exports.write("csv", [one])
    for row in csv.reader(io.StringIO(text, newline="")):
        for cell in row:
            assert not re.match(r"\s*[=+@]", cell)
            assert not cell.startswith("-") or float(cell) < 0
    (row,) = table(text)
    assert row["fields.note"] == evil
    assert row[r"fields.a\.b.=x"] == "-2"
    assert (row["fields.low"], row["fields.empty"]) == (-2, "")
    assert json.loads(row["fields.list"]) == [evil]
    (same,) = json.loads(exports.write("json", [one]))["items"]
    assert same["fields"]["note"] == evil


def test_an_encrypted_item_gives_none_of_its_content(exports: Exports) -> None:
    pg = exports.world.pg
    # As if an older decoder had kept what it must not keep.
    pg.execute(
        """UPDATE radio.event SET raw='\\x5ec2e7',fields=fields||'{"text":"SECRET","frame_hex":"5ec2e7",
            "decoded":{"payload":"SECRET","short_text_2":"SECRET","hex":"5ec2e7","deep":[{"message":"SECRET"}],"colour":1}}' WHERE encrypted"""
    )
    pg.execute(
        """INSERT INTO radio.document(event_id,part,t,freq_hz,protocol_id,text,text_hash)
        SELECT id,'transcript',t,freq_hz,protocol_id,'SECRET',md5('x')::uuid FROM radio.event WHERE encrypted"""
    )
    pg.execute(
        "UPDATE radio.call SET mp3='/invented/audio/kept.mp3' FROM radio.event e WHERE e.id=event_id AND encrypted"
    )
    items = exports.items("e.encrypted")
    for subject in ("text", "decoded.payload", "field.text"):
        change(exports.client, "correction", "SECRET", items[0]["key"], subject=subject)
    for format_ in ("csv", "json", "jsonl"):
        text = exports.write(format_, items)
        assert "SECRET" not in text
        assert "5ec2e7" not in text
        assert "kept.mp3" not in text
        assert "/audio" not in text
        assert "/clips" not in text
    binary, _ = exports.binary("pcapng", items)
    assert b"SECRET" not in binary and b"5ec2e7" not in binary
    assert len(items) == 6
    # Only the status says it here, as for a call whose encryption was found later.
    pg.execute("UPDATE radio.event SET encrypted=false WHERE encrypted")
    assert "SECRET" not in exports.write("json", items)


def test_an_encrypted_item_of_any_kind_with_every_field(exports: Exports) -> None:
    pg, items = exports.world.pg, exports.items("e.kind='message' AND e.checked='passed'")[:4]
    for item, kind in zip(items, secret.KINDS, strict=True):
        secret.fill(pg, item["key"], kind)
        for subject in ("something_new", "decoded.status", "field.text"):
            change(exports.client, "correction", "SAID by the owner", item["key"], subject=subject)
        change(exports.client, "correction", "EX-2", item["key"], subject="source")
    rows = exports.rows(f"e.event_key IN ({','.join(repr(one['key']) for one in items)})")
    assert sorted(row["kind"] for row in rows) == sorted(secret.KINDS)
    for row in rows:
        shown = secret.told(row["fields"])
        secret.check(secret.told(row), json.dumps(row))
        for name in secret.OPEN - {"service", "protected"}:
            for place in ("top", "decoded", "facts"):
                assert f"<{place} {name}>" in shown, name
        assert {"<open in open>", "<open list>"} <= shown
        assert row["fields"]["parties"] == [
            {"scheme": "example", "role": "sender", "value": "EX-1"}
        ]
        assert row["corrections"].keys() == {"source"}
        assert row["call"]["status"] == "encrypted" and row["signal"]["symbol_rate"] == 4800
        assert row["encrypted"] and row["time"] and row["freq_hz"] and row["identities"]
        assert not any(row[name] for name in ("texts", "transcripts", "measurements", "position"))
        # The panel withholds the same fields, by the same rule.
        panel = exports.client.get(f"/api/v1/items/{row['key']}").json()
        secret.check(secret.told(panel), json.dumps(panel))
        assert {one for one in secret.told(panel) if one.startswith("<top")} == {
            one for one in shown if one.startswith("<top")
        }
    text = exports.write("csv", items)
    secret.check(secret.told(text), text)


def test_partial_decode_keeps_unverified_values(exports: Exports) -> None:
    # A previously loaded reading can have projections that the partial
    # panel now hides. Its source fields must remain beside the warning.
    item = exports.items("p.name='example-sensor'")[0]
    exports.world.pg.execute(
        """UPDATE radio.event e SET checked='failed',fields=jsonb_build_object(
            'partial_decode',jsonb_build_object('reason','check_failed'),
            'decoded',jsonb_build_object(
                'parties',(SELECT jsonb_agg(jsonb_build_object(
                    'scheme',p.scheme,'value',p.value,'role',x.role))
                    FROM radio.event_party x JOIN radio.party p ON p.id=x.party_id
                    WHERE x.event_id=e.id),
                'measurements',(SELECT jsonb_agg(jsonb_build_object(
                    'name',m.name,'unit',m.unit,'value',m.value))
                    FROM radio.measurement m WHERE m.event_id=e.id)))
            WHERE event_key=%s""",
        (item["key"],),
    )
    response = exports.client.get(
        f"/api/v1/items/{item['key']}", params={"recording": item["recording"]}
    )
    assert response.status_code == 200
    panel = response.json()
    assert panel["identities"] == panel["readings"] == []
    fields = {part["name"]: part for part in panel["fields"]}
    for name in ("parties", "measurements"):
        assert fields[name]["parts"]
        assert '"find":' not in json.dumps(fields[name])


def test_partial_decode_stays_with_its_event(exports: Exports) -> None:
    items = exports.items("e.kind='frame' AND NOT e.encrypted AND e.checked='passed'")[:6]
    cases = [
        ("failed", {"reason": "check_failed", "corrected": 0, "fields": ["text", "digits"]}),
        ("none", {"reason": "repeat_only"}),
        ("none", {"reason": "no_check"}),
        ("none", {"reason": "truncated", "corrected": 2}),
        ("none", {"reason": "truncated"}),
    ]
    for item, (check, marker) in zip(items[:-1], cases, strict=True):
        decoded = {"text": "A?C", "digits": [1, None, 3], "protected": item == items[-2]}
        fields = {"partial_decode": marker, "decoded": decoded, "certainty": "measured"}
        exports.world.pg.execute(
            "UPDATE radio.event SET fields=%s,checked=%s WHERE event_key=%s",
            (json.dumps(fields), check, item["key"]),
        )

    def detail(item: dict[str, str]) -> dict[str, Any]:
        reply = exports.client.get(
            f"/api/v1/items/{item['key']}", params={"recording": item["recording"]}
        )
        assert reply.status_code == 200, reply.text
        return reply.json()

    assert "partial_decode" not in detail(items[-1])
    document = exports.client.get("/api/v1/openapi.json").json()
    schema = document["components"]["schemas"]["ItemDetail"]
    validator = Draft202012Validator(document).evolve(schema=schema)
    rows = {row["key"]: row for row in json.loads(exports.write("json", items))["items"]}
    csv_rows = {row["key"]: row for row in table(exports.write("csv", items))}
    for item, (check, marker) in zip(items[:-1], cases, strict=True):
        panel = detail(item)
        assert panel["partial_decode"] == marker
        assert panel["checks"]["payload"][0]["value"] == check
        if "corrected" in marker:
            assert [part["value"] for part in panel["checks"]["corrected"]] == [marker["corrected"]]
        assert panel["identities"] == panel["position"] == []
        validator.validate(panel)
        row, flat = rows[item["key"]], csv_rows[item["key"]]
        assert row["checked"] == flat["checked"] == check
        assert row["fields"]["partial_decode"] == marker
        assert flat["fields.partial_decode.reason"] == marker["reason"]
        assert row["identities"] == [] and row["position"] is None
        if item == items[-2]:
            assert panel["encrypted"] and "A?C" not in json.dumps([panel, row, flat])
            assert "digits" not in row["fields"]["decoded"]
        else:
            fields = {one["name"]: one for one in panel["fields"]}
            assert fields["text"]["value"] == "A?C"
            assert [p["value"] for p in fields["digits"]["parts"]] == [1, None, 3]
            assert row["fields"]["decoded"]["text"] == "A?C"
            assert json.loads(flat["fields.decoded.digits"]) == [1, None, 3]
    assert "partial_decode" in schema["properties"]


def test_a_protected_body_is_encrypted_too(exports: Exports) -> None:
    """Such a message is not marked in its column, but its fields say so."""
    pg = exports.world.pg
    items = exports.items("e.kind='message' AND e.checked='passed'")[:2]
    clear = exports.ask(format="json", items=items)
    exports.claim()
    assert "invented secret" not in exports.finish(clear)
    say = """UPDATE radio.event SET fields='{"decoded":{"protected":true,"slot":1,
        "text":"invented secret","measurements":[{"name":"x","unit":"y","value":77.125}]}}'
        WHERE event_key=%s"""
    pg.execute(say, (items[0]["key"],))
    # A download redacts only the row whose protection changed after it was written.
    reply = exports.client.get(f"/api/v1/exports/{clear['id']}/file")
    assert reply.status_code == 200 and "invented secret" not in reply.text
    revised = json.loads(reply.content)["items"]
    changed = next(row for row in revised if row["key"] == items[0]["key"])
    assert changed["encrypted"] and changed["texts"] == {}
    # A new one leaves the content out, and finish() gets it.
    rows = json.loads(exports.write("json", items))["items"]
    row = next(row for row in rows if row["key"] == items[0]["key"])
    assert row["encrypted"]
    assert row["fields"] == {"decoded": {"protected": True, "slot": 1}} and row["texts"] == {}
    panel = exports.client.get(f"/api/v1/items/{items[0]['key']}").json()
    assert panel["encrypted"] and "invented secret" not in json.dumps(panel)


def test_an_item_that_turns_out_encrypted_is_redacted(exports: Exports) -> None:
    items = exports.items("e.kind='call'")
    made = exports.ask(format="json", items=items)
    exports.claim()
    exports.finish(made)
    changed_key = exports.items("e.kind='call' AND NOT e.encrypted")[0]["key"]
    exports.world.pg.execute(
        "UPDATE radio.event SET encrypted=true WHERE event_key=%s", (changed_key,)
    )
    reply = exports.client.get(f"/api/v1/exports/{made['id']}/file")
    assert reply.status_code == 200
    rows = json.loads(reply.content)["items"]
    changed = next(row for row in rows if row["key"] == changed_key)
    assert changed["encrypted"] and changed["texts"] == {} and changed["raw_hex"] is None


def test_an_item_that_goes_does_not_hide_one_that_turns_out_encrypted(exports: Exports) -> None:
    pg = exports.world.pg
    made = exports.ask(format="json", items=exports.items("e.kind='call'"))
    exports.claim()
    exports.finish(made)
    address = f"/api/v1/exports/{made['id']}"
    # One less that was withheld, and one less that was not: neither is a reason to refuse.
    for which in ("encrypted", "NOT encrypted"):
        pg.execute(
            f"""DELETE FROM radio.event WHERE id=(SELECT max(id) FROM radio.event
            WHERE kind='call' AND {which})"""
        )
        assert exports.client.get(f"{address}/file").status_code == 200
    # Now as many are encrypted as when the file was written, but not the same ones.
    pg.execute(
        """UPDATE radio.event SET encrypted=true WHERE id=(SELECT min(id) FROM radio.event
        WHERE kind='call' AND NOT encrypted)"""
    )
    assert pg.execute("SELECT count(*) FROM radio.event WHERE encrypted").fetchone() == (6,)
    reply = exports.client.get(f"{address}/file")
    assert reply.status_code == 200
    assert exports.client.head(f"{address}/file").status_code == 200
    assert exports.client.get(f"{address}/check").status_code == 200


def test_csv_redaction_survives_large_padding_on_a_later_download(exports: Exports) -> None:
    pg = exports.world.pg
    items = exports.items(
        "e.kind='message' AND EXISTS(SELECT FROM radio.document d "
        "WHERE d.event_id=e.id AND d.part='message')"
    )[:6]
    assert len(items) == 6
    # Each cell stays below the default csv field limit; together they remove more than it.
    chunk = "invented " * 5000
    pg.execute(
        "UPDATE radio.document d SET text=%s FROM radio.event e "
        "WHERE d.event_id=e.id AND d.part='message' AND e.event_key = ANY(%s)",
        (chunk, [one["key"] for one in items[:4]]),
    )
    made = exports.ask(format="csv", items=items)
    assert exports.claim() == UUID(made["id"])
    before = table(exports.finish(made))
    found = exports.show(made)
    address = found["file"]
    pg.execute(
        "UPDATE radio.event SET encrypted=true WHERE event_key = ANY(%s)",
        ([one["key"] for one in items[:4]],),
    )
    first = exports.client.get(address)
    assert first.status_code == 200, first.text
    assert len(first.content) == found["bytes"]
    pg.execute(
        "UPDATE radio.event SET encrypted=true WHERE event_key = ANY(%s)",
        ([items[4]["key"]],),
    )
    second = exports.client.get(address)
    assert second.status_code == 200, second.text
    assert len(second.content) == found["bytes"]
    after = table(second.text)
    assert [row["key"] for row in after] == [row["key"] for row in before]
    original = {row["key"]: row for row in before}
    changed = {one["key"] for one in items[:5]}
    for row in after:
        if row["key"] in changed:
            assert row["encrypted"] == "true"
            assert not row["texts.message"]
            assert not row["raw_hex"]
    assert chunk not in first.text and chunk not in second.text
    unchanged = [row for row in after if row["key"] not in changed]
    assert unchanged and all(row == original[row["key"]] for row in unchanged)


@pytest.mark.parametrize("format_", ["json", "csv"])
def test_redaction_padding_stays_bounded(exports: Exports, format_: str) -> None:
    pg = exports.world.pg
    items = exports.items(
        "e.kind='message' AND EXISTS(SELECT FROM radio.document d "
        "WHERE d.event_id=e.id AND d.part='message')"
    )[:64]
    assert len(items) == 64
    text = "invented " * 6000
    pg.execute(
        "UPDATE radio.document d SET text=%s FROM radio.event e "
        "WHERE d.event_id=e.id AND d.part='message' AND e.event_key = ANY(%s)",
        (text, [one["key"] for one in items]),
    )
    made = exports.ask(format=format_, items=items)
    assert exports.claim() == UUID(made["id"])
    exports.finish(made)
    pg.execute(
        "UPDATE radio.event SET encrypted=true WHERE event_key = ANY(%s)",
        ([one["key"] for one in items],),
    )
    gc.collect()
    tracemalloc.start()
    tracemalloc.reset_peak()
    try:
        reply = exports.client.get(f"/api/v1/exports/{made['id']}/check")
    finally:
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
    assert reply.status_code == 200, reply.text
    removed = len(text) * len(items)
    assert peak < removed // 2, "redaction padding must stay bounded"
    found = exports.show(made)
    reply = exports.client.get(found["file"])
    assert reply.status_code == 200 and len(reply.content) == found["bytes"]
    assert text not in reply.text


def _rewrite_source(folder: Path, format_: str, rows: int) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    source = folder / f"source.{format_}"
    if format_ == "json":
        with source.open("wb") as file:
            header = {"export": {"version": 1, "made": "2025-01-01T00:00:00Z", "items": rows}}
            file.write(export._json(header).encode() + b',\n"items":[\n')
            for place in range(1, rows + 1):
                row = {
                    "key": f"{place:064x}",
                    "state": "present",
                    "texts": {"message": f"invented text {place}"},
                    "raw_hex": "5ec2e7",
                    "links": {"item": "invented", "audio": "invented", "clips": "invented"},
                    "fields": {"decoded": {"text": f"invented text {place}"}},
                }
                file.write(export._json(row).encode() + (b",\n" if place < rows else b"\n"))
            file.write(b"]}\n")
    else:
        columns = [
            "key",
            "state",
            "encrypted",
            "texts.message",
            "raw_hex",
            "links.audio",
            "links.clips",
            "tags",
        ]
        with source.open("w", newline="") as file:
            writer = csv.writer(file, quoting=csv.QUOTE_STRINGS, lineterminator="\r\n")
            writer.writerow(columns)
            for place in range(1, rows + 1):
                writer.writerow(
                    [
                        f"{place:064x}",
                        "present",
                        "false",
                        f"invented text {place}",
                        "5ec2e7",
                        "invented",
                        "invented",
                        "[]",
                    ]
                )
    return source


@pytest.mark.parametrize("format_", ["json", "csv"])
def test_rewrite_tracks_only_changed_rows(tmp_path: Path, format_: str) -> None:
    rows = 150_000
    changed = {rows}
    source = _rewrite_source(tmp_path / "large", format_, rows)
    target = tmp_path / f"target.{format_}"
    gc.collect()
    tracemalloc.start()
    tracemalloc.reset_peak()
    try:
        with source.open("rb") as reader, target.open("wb") as writer:
            if format_ == "json":
                found = export._rewrite_json(reader, writer, changed)
            else:
                found = export._rewrite_csv(reader, writer, changed)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert found == changed
    assert peak < 1 << 20, f"row tracking allocated {peak} bytes"

    changed_line = rows + (2 if format_ == "json" else 1)
    changed_output = b""
    with source.open("rb") as old, target.open("rb") as new:
        number = 0
        while True:
            left, right = old.readline(), new.readline()
            if not left and not right:
                break
            number += 1
            assert left and right, "rewrite changed the number of rows"
            if number == changed_line:
                changed_output = right
            else:
                assert left == right
    assert changed_output
    if format_ == "json":
        row = json.loads(changed_output)
        assert row["encrypted"] is True
        assert row["texts"] == {} and row["raw_hex"] is None
        assert row["links"]["audio"] is None and row["links"]["clips"] is None
        assert "invented text" not in json.dumps(row)
    else:
        with target.open("r", newline="") as file:
            header = next(csv.reader(file, quoting=csv.QUOTE_STRINGS))
        cells = next(
            csv.reader(io.StringIO(changed_output.decode(), newline=""), quoting=csv.QUOTE_STRINGS)
        )
        row = dict(zip(header, cells, strict=True))
        assert row["encrypted"] == "true"
        assert not row["texts.message"] and not row["raw_hex"]
        assert not row["links.audio"] and not row["links.clips"]

    short = _rewrite_source(tmp_path / "short", format_, 3)
    missing = tmp_path / f"missing.{format_}"
    with short.open("rb") as reader, missing.open("wb") as writer:
        found = (
            export._rewrite_json(reader, writer, {4})
            if format_ == "json"
            else export._rewrite_csv(reader, writer, {4})
        )
    assert found == set()
    assert not {4} <= found


@pytest.mark.parametrize("format_", ["json", "csv"])
def test_redaction_keeps_the_disk_reserve(
    exports: Exports, monkeypatch: pytest.MonkeyPatch, format_: str
) -> None:
    pg = exports.world.pg
    items = exports.items(
        "e.kind='message' AND EXISTS(SELECT FROM radio.document d "
        "WHERE d.event_id=e.id AND d.part='message')"
    )[:4]
    made = exports.ask(format=format_, items=items)
    assert exports.claim() == UUID(made["id"])
    exports.finish(made)
    exports.tidy()
    found = exports.show(made)
    path = exports.folder / f"{made['id']}.{format_}"
    original = path.read_bytes()
    pg.execute("UPDATE radio.event SET encrypted=true WHERE event_key=%s", (items[0]["key"],))
    # CSV writes the rewritten file and a full-sized padded copy beside it.
    needed = found["bytes"] * (2 if format_ == "csv" else 1)

    monkeypatch.setattr(
        export.shutil,
        "disk_usage",
        lambda _: SimpleNamespace(free=needed + export.SPARE_BYTES - 1),
    )
    reply = exports.client.get(found["file"])
    assert reply.status_code == 503
    assert reply.json()["error"]["code"] == "disk_full"
    assert path.read_bytes() == original
    assert {one.name for one in exports.folder.iterdir()} <= {
        path.name,
        f"{made['id']}.withheld",
        f"{made['id']}.redact",
    }

    monkeypatch.setattr(
        export.shutil,
        "disk_usage",
        lambda _: SimpleNamespace(free=needed + export.SPARE_BYTES),
    )
    reply = exports.client.get(found["file"])
    assert reply.status_code == 200, reply.text
    assert len(reply.content) == found["bytes"]
    assert path.stat().st_size == found["bytes"]


@pytest.mark.parametrize("format_", ["json", "csv"])
def test_abandoned_redaction_files_are_reclaimed(
    exports: Exports, monkeypatch: pytest.MonkeyPatch, format_: str
) -> None:
    pg = exports.world.pg
    items = exports.items(
        "e.kind='message' AND EXISTS(SELECT FROM radio.document d "
        "WHERE d.event_id=e.id AND d.part='message')"
    )[:4]
    made = exports.ask(format=format_, items=items)
    number = UUID(made["id"])
    assert exports.claim() == number
    exports.finish(made)
    exports.tidy()
    found = exports.show(made)
    pg.execute("UPDATE radio.event SET encrypted=true WHERE event_key=%s", (items[0]["key"],))
    created: list[Path] = []
    real_mkstemp = tempfile.mkstemp

    def mkstemp(*args: Any, **kwargs: Any) -> tuple[int, str]:
        fd, name = real_mkstemp(*args, **kwargs)
        created.append(Path(name))
        return fd, name

    with monkeypatch.context() as patch:
        patch.setattr(export.tempfile, "mkstemp", mkstemp)
        reply = exports.client.get(found["file"])
    assert reply.status_code == 200, reply.text
    assert created and all(path.name.endswith(export.REWRITE_SUFFIX) for path in created)
    assert not any(path.exists() for path in created)

    # A redaction killed mid-write leaves its rewrite files behind.
    stale = [exports.folder / f"{number}.{tag}.rewrite" for tag in ("first", "second")]
    for path in stale:
        path.write_bytes(b"invented partial rewrite")
    lock_path = exports.folder / f"{number}.redact"
    with os.fdopen(
        os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+b"
    ) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        exports.tidy()
        assert all(path.exists() for path in stale)
    exports.tidy()
    assert not any(path.exists() for path in stale)
    assert (exports.folder / f"{number}.{format_}").exists()
    assert (exports.folder / f"{number}.withheld").exists()
    orphan = uuid4()
    orphan_file = exports.folder / f"{orphan}.orphan.rewrite"
    orphan_file.write_bytes(b"invented orphan")
    exports.tidy()
    assert not orphan_file.exists()
    assert not (exports.folder / f"{orphan}.redact").exists()


@pytest.mark.parametrize("format_", ["json", "csv"])
def test_redaction_manifest_is_replaced_atomically(
    exports: Exports, monkeypatch: pytest.MonkeyPatch, format_: str
) -> None:
    items = exports.items(
        "e.kind='message' AND NOT e.encrypted AND EXISTS(SELECT FROM radio.document d "
        "WHERE d.event_id=e.id AND d.part='message')"
    )[:4]
    made = exports.ask(format=format_, items=items)
    number = UUID(made["id"])
    assert exports.claim() == number
    exports.finish(made)
    exports.tidy()
    found = exports.show(made)
    notes_path = exports.folder / f"{number}.withheld"
    old_notes = notes_path.read_bytes()
    assert len(old_notes) == len(items) and old_notes[0] == 0

    blocked, release = Event(), Event()
    replaced: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        source, target = Path(src), Path(dst)
        replaced.append((source, target))
        if target == notes_path:
            blocked.set()
            assert release.wait(5)
        real_replace(source, target, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(export.os, "replace", replace)
        worker = Thread(
            target=export._redact,
            args=(exports.world.settings, number, format_, {1}, found["bytes"]),
        )
        worker.start()
        assert blocked.wait(5), "manifest was not replaced atomically"
        for _ in range(10):
            assert export._kept(exports.world.settings, number, format_) == (
                old_notes,
                found["bytes"],
            )
        release.set()
        worker.join(10)
        assert not worker.is_alive()
    new_notes = (exports.folder / f"{number}.withheld").read_bytes()
    assert len(new_notes) == len(old_notes) and new_notes != old_notes
    assert export._kept(exports.world.settings, number, format_) == (
        new_notes,
        found["bytes"],
    )
    assert any(
        target == notes_path and source.name.endswith(export.REWRITE_SUFFIX)
        for source, target in replaced
    )
    assert not list(exports.folder.glob(f"{number}.*{export.REWRITE_SUFFIX}"))


def test_a_row_without_content_is_no_reason_to_refuse(exports: Exports) -> None:
    """An item that was gone when its row was written, and comes back encrypted."""
    pg = exports.world.pg
    items = exports.items("p.name='pocsag'")[:20]
    made = exports.ask(format="csv", items=items)
    new = "f" * 64
    change = "UPDATE radio.event SET event_key_bytes=decode(%s,'hex'),uid=left(%s,32)::uuid WHERE event_key=%s"
    pg.execute(change, (new, new, items[3]["key"]))
    exports.claim()
    assert "gone" in exports.finish(made)
    pg.execute(change, (items[3]["key"], items[3]["key"], new))
    pg.execute("UPDATE radio.event SET encrypted=true WHERE event_key=%s", (items[3]["key"],))
    address = f"/api/v1/exports/{made['id']}/check"
    assert exports.client.get(address).json() == exports.show(made)
    pg.execute("UPDATE radio.event SET encrypted=true WHERE event_key=%s", (items[4]["key"],))
    assert exports.client.get(address).status_code == 200
    # Without the notes of what was withheld nobody can tell, so the file stays here.
    pg.execute("UPDATE radio.event SET encrypted=false WHERE event_key=%s", (items[4]["key"],))
    (notes,) = exports.folder.glob("*.withheld")
    notes.write_bytes(notes.read_bytes()[:-1])
    assert exports.client.get(address).json()["error"]["code"] == "file_changed"
    notes.unlink()
    assert exports.client.get(address).json()["error"]["code"] == "no_file"


def test_no_stored_place_and_no_row_number(exports: Exports) -> None:
    pg = exports.world.pg
    pg.execute(
        """UPDATE radio.event e SET fields=coalesce(fields,'{}')||jsonb_build_object('file','x.mp3',
            'recording','y.iq','log','cannot open '||r.path||' now','deep',jsonb_build_array(r.path))
        FROM radio.recording r WHERE r.id=e.recording_id AND kind='call'"""
    )
    pg.execute(
        """UPDATE radio.recording SET setup='{"gain":3,"home":"/invented/x","serial":"EX-1"}'"""
    )
    # Numbers that nothing else in the file has.
    # The public event view spans the physical hot and monthly tables.
    pg.execute("ALTER TABLE radio.hot_event DISABLE TRIGGER ALL")
    pg.execute("ALTER TABLE radio.frame DISABLE TRIGGER ALL")
    items = exports.items()
    texts = [exports.write(format_, items) for format_ in ("csv", "json", "jsonl")]
    numbers = {str(n) for (n,) in pg.execute("SELECT id FROM radio.event")}
    for text in texts:
        assert "/invented" not in text
        assert not re.search(r"\.(iq|mp3)\b", text)
        assert "[stored file] now" in text
    binary, _ = exports.binary("pcapng", items)
    assert b"/invented" not in binary and not re.search(rb"\.(iq|mp3)\b", binary)
    names: set[str] = set()

    def walk(value: Any, name: str = "") -> None:
        if isinstance(value, dict):
            for key, one in value.items():
                walk(one, f"{name}.{key}")
        elif isinstance(value, list):
            for one in value:
                walk(one, name)
        elif name.endswith((".key", ".copy_of", ".id", "_id", ".conversation", ".call")):
            names.add(name)
            assert value is None or str(value) not in numbers, name

    rows = json.loads(texts[1])["items"]
    walk(rows)
    assert ".conversation.key" in names
    known = {one["key"] for one in items}
    talks = [row["conversation"] for row in rows if row["conversation"]]
    assert talks
    assert {talk["key"] for talk in talks} <= known
    assert rows[0]["recording"]["setup"] == {"gain": 3, "home": None, "serial": "EX-1"}


def test_items_that_arrive_or_go_during_an_export(exports: Exports) -> None:
    world = exports.world
    texts = world.load("mine", *((f"invented {n}", n) for n in range(20)))
    items = [one for one in exports.items() if one["key"] in texts.values()]
    made = exports.ask(format="json", items=items)
    exports.claim()
    assert exports.step(made)
    assert 0 < exports.show(made)["written"] < 20
    world.load("later", ("invented later", 40))
    gone = texts["invented 0"]  # the newest comes first, so this one is not written yet
    world.pg.execute("DELETE FROM radio.event WHERE event_key=%s", (gone,))
    rows = json.loads(exports.finish(made))["items"]
    assert {row["key"] for row in rows} == set(texts.values())
    assert [row["key"] for row in rows if row["state"] == "gone"] == [gone]
    (row,) = [row for row in rows if row["key"] == gone]
    assert row.keys() == {"key", "state", "moved_to", "recording"}


def test_a_moved_item_is_followed(exports: Exports) -> None:
    world = exports.world
    key = world.load("move", ("invented text", 1))["invented text"]
    (one,) = [one for one in exports.items() if one["key"] == key]
    change(exports.client, "note", "stays", key)
    new = world.load("move", ("invented text", 1.2), version="2")["invented text"]
    world.run(edits.relink)
    assert new != key
    (row,) = json.loads(exports.write("json", [one]))["items"]
    assert (row["key"], row["state"], row["moved_to"]) == (key, "moved", new)
    assert (row["note"], row["texts"]) == ("stays", {"message": "invented text"})
    assert new in row["links"]["clips"]


@pytest.mark.parametrize("format_", ["csv", "json"])
def test_a_worker_that_dies_leaves_no_double_rows(exports: Exports, format_: str) -> None:
    items = exports.items("p.name='pocsag'")[:40]
    wanted = exports.write(format_, items)
    made = exports.ask(format=format_, items=items)
    exports.claim()
    number, again = UUID(made["id"]), True
    while again:

        async def lost(conn: Any) -> None:
            await jobs.step(conn, number, exports.worker)
            raise ConnectionError  # the file is written and the step is not saved

        with pytest.raises(ConnectionError):
            exports.world.run(lost)
        assert exports.show(made)["state"] == "running"
        again = exports.step(made)
    text = exports.client.get(exports.show(made)["file"]).text
    # Each JSON file says when it was made.
    made_at = re.compile(r'"made":"[^"]*"')
    assert made_at.sub("", text) == made_at.sub("", wanted.replace("\r\n", "\r\n"))


@pytest.mark.parametrize("part", ["start", "next", "ready"])
def test_a_slow_root_does_not_hold_up_the_others(
    exports: Exports, monkeypatch: pytest.MonkeyPatch, part: str
) -> None:
    """The folder check waits for a root that does not answer. Other work goes on meanwhile."""
    settings, items = exports.world.settings, exports.items("e.kind='call'")[:3]
    made = exports.ask(format="json", items=items)
    number = UUID(made["id"])
    exports.claim()
    if part == "ready":
        exports.finish(made)

    async def work(conn: Any) -> Any:
        if part == "start":
            selection = await export.fix(conn, items)
            return await export.start(conn, settings, "json", selection, "http://invented")
        if part == "ready":
            return await export.ready(conn, settings, number)
        async with conn.cursor(row_factory=class_row(jobs.Job)) as cursor:
            await cursor.execute(
                """SELECT id,kind,spec,cancel,progress,total,place,result FROM viewer.job
                WHERE id=%s""",
                (number,),
            )
            return await export._next(conn, await cursor.fetchone())

    async def beside(conn: Any) -> tuple[Any, float]:
        """The result of the work, and the longest pause of a heartbeat that ran beside it."""
        pause, last = 0.0, time.monotonic()

        async def beat() -> None:
            nonlocal pause, last
            while True:
                await asyncio.sleep(0.01)
                now = time.monotonic()
                pause, last = max(pause, now - last), now

        heart = asyncio.create_task(beat())
        await asyncio.sleep(0.05)
        found = await work(conn)
        await asyncio.sleep(0.05)
        heart.cancel()
        return found, pause

    away, asked = Event(), []
    root, real = settings.roots["audio"].folder, Path.resolve

    def resolve_slowly(path: Path, strict: bool = False) -> Path:
        if path == root:
            asked.append(path)
            away.wait(30)
        return real(path, strict)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "resolve", resolve_slowly)
        try:
            found, pause = exports.world.run(beside)
        finally:
            away.set()
    assert found and asked
    assert pause < 0.5, f"everything else stood still for {pause:.2f} s"


@pytest.mark.parametrize("format_", ["csv", "json"])
def test_cancel_in_the_middle(exports: Exports, format_: str) -> None:
    made = exports.ask(format=format_, items=exports.items()[:100])
    early = exports.client.get(f"/api/v1/exports/{made['id']}/file")
    assert (early.status_code, early.json()["error"]["code"]) == (409, "not_finished")
    exports.claim()
    for _ in range(18):  # a CSV file has its first rows after all items were read
        assert exports.step(made) or format_ == "json"
        if exports.show(made)["written"]:
            break
    assert [path.suffix for path in exports.folder.iterdir()]
    half = exports.show(made)
    assert 0 < half["written"] < 100
    assert 0 < half["share"] < 1
    assert half["file"] is None
    assert exports.client.post(f"/api/v1/jobs/{made['id']}/cancel", json={}).status_code == 200
    assert not exports.step(made)
    after = exports.show(made)
    assert (after["state"], after["file"]) == ("cancelled", None)
    assert f"{half['written']} of 100 rows were written" in after["message"]
    late = exports.client.get(f"/api/v1/exports/{made['id']}/file")
    assert (late.status_code, late.json()["error"]["code"]) == (410, "no_file")
    exports.tidy()
    assert list(exports.folder.iterdir()) == []
    assert exports.world.pg.execute("SELECT count(*) FROM viewer.selection").fetchone() == (0,)


def test_a_failed_export_says_how_far_it_came(exports: Exports, start: Callable) -> None:
    made = exports.ask(format="json", items=exports.items()[:50])
    exports.claim()
    exports.step(made)
    exports.world.pg.execute("DELETE FROM viewer.selection_item WHERE place>30")
    exports.world.pg.execute("UPDATE viewer.job SET lease=now()")
    start()
    job = until(exports.client, made["id"], finished)
    found = exports.show(made)
    assert (job["state"], found["state"], found["file"]) == ("failed", "failed", None)
    assert "list of this export is not whole" in found["message"]
    assert "30 of 50 rows were written, and there is no file." in found["message"]
    assert not list(exports.folder.glob("*.json"))


def test_a_file_that_was_cut_is_not_sent(exports: Exports) -> None:
    made = exports.ask(format="json", items=exports.items()[:9])
    exports.claim()
    exports.finish(made)
    (path,) = exports.folder.glob("*.json")
    path.write_bytes(path.read_bytes()[:-10])
    address = f"/api/v1/exports/{made['id']}/file"
    assert exports.client.get(address).json()["error"]["code"] == "file_changed"
    path.unlink()
    assert exports.client.get(address).json()["error"]["code"] == "no_file"


def test_a_file_is_kept_for_a_day(exports: Exports) -> None:
    made = exports.ask(format="csv", items=exports.items()[:9])
    exports.claim()
    exports.finish(made)
    exports.tidy()
    assert {path.suffix for path in exports.folder.iterdir()} == {".csv", ".withheld"}
    exports.world.pg.execute("UPDATE viewer.job SET finished=finished-interval '25 hours'")
    found = exports.show(made)
    assert (found["state"], found["file"]) == ("expired", None)
    # A list whose dialog was closed goes too, and one with a change stays with its history.
    pg = exports.world.pg
    pg.execute("INSERT INTO viewer.selection(items,made) VALUES(0,now()-interval '25 hours')")
    pg.execute("INSERT INTO viewer.selection(items) VALUES(77)")
    pg.execute(
        """WITH kept AS (INSERT INTO viewer.selection(items,made)
            VALUES(88,now()-interval '25 hours') RETURNING id)
        INSERT INTO viewer.change_set(source,edit,selection) SELECT 'owner','{}',id FROM kept"""
    )
    exports.tidy()
    assert list(exports.folder.iterdir()) == []
    left = pg.execute("SELECT items FROM viewer.selection ORDER BY items").fetchall()
    assert left == [(77,), (88,)]


@pytest.mark.parametrize("format_", ["json", "csv"])
def test_finished_exports_keep_the_newest_that_fit(
    exports: Exports, monkeypatch: pytest.MonkeyPatch, format_: str
) -> None:
    items = exports.items()[:3]

    def finish(format_: str) -> dict[str, Any]:
        made = exports.ask(format=format_, items=items)
        exports.claim()
        exports.finish(made)
        return exports.show(made)

    old, middle = finish("csv"), finish(format_)
    # Two matching exports and their one-byte-per-item records fit exactly.
    limit = 2 * (middle["bytes"] + len(items))
    world = exports.world
    original = world.config.read_text()

    def budget(size: int) -> None:
        world.config.write_text(
            original.replace("[viewer]", f"[viewer]\nexport_limit_bytes={size}")
        )
        monkeypatch.setattr(jobs, "settings", resolve(load(world.config).viewer, world.folder))

    budget(limit)
    last = finish(format_)
    assert exports.show(old)["state"] == "expired"
    assert exports.client.get(old["file"]).status_code == 410
    assert not list(exports.folder.glob(f"{old['id']}.*"))
    for kept in (middle, last):
        assert exports.client.get(kept["file"]).status_code == 200

    exports.tidy()
    assert sum(file.stat().st_size for file in exports.folder.iterdir()) == limit

    # Apply a lower setting even without a new export. Leave the running one alone.
    running = exports.ask(format=format_, items=items)
    exports.claim()
    assert exports.step(running)
    budget(limit - 1)
    exports.tidy()
    assert exports.show(middle)["file"] is None
    assert not list(exports.folder.glob(f"{middle['id']}.*"))
    assert exports.client.get(last["file"]).status_code == 200
    exports.finish(running)
    assert exports.show(last)["state"] == "expired"


def test_one_export_must_fit_by_itself(exports: Exports, monkeypatch: pytest.MonkeyPatch) -> None:
    one = exports.items()[:1]
    made = exports.ask(format="json", items=one)
    exports.claim()
    exports.finish(made)
    kept = exports.show(made)
    limit = kept["bytes"] + 1
    monkeypatch.setattr(jobs, "settings", replace(exports.world.settings, export_limit_bytes=limit))
    bigger = exports.ask(format="json", items=exports.items()[:2])
    exports.claim()
    with pytest.raises(export.Problem, match="limit for finished exports"):
        while exports.step(bigger):
            pass
    assert exports.client.get(kept["file"]).status_code == 200


def test_what_cannot_be_exported(exports: Exports, monkeypatch: pytest.MonkeyPatch) -> None:
    one = exports.items()[:1]
    code = lambda status, **body: exports.ask(status, **body)["error"]["code"]
    assert code(400, format="xml", items=one) == "bad_format"
    assert code(400, format=["csv"], items=one) == "bad_format"
    assert code(400, format="csv") == "bad_export"
    assert code(400, format="csv", items=[]) == "bad_items"
    assert code(400, format="csv", items=[{"key": "../x", "recording": "y"}]) == "bad_items"
    assert code(404, format="csv", selection=str(uuid4())) == "no_selection"
    monkeypatch.setattr(export, "MOST_ITEMS", 2)
    assert code(409, format="csv", items=exports.items()[:3]) == "too_many"
    for _ in range(export.MOST_OPEN):
        exports.ask(format="csv", items=one)
    assert code(503, format="csv", items=one) == "exports_busy"
    exports.folder.parent.chmod(0o755)
    assert code(500, format="csv", items=one) == "copies_not_private"
    exports.client.app.app.state.settings = replace(exports.world.settings, copies=None)
    assert code(409, format="csv", items=one) == "exports_off"
    # A page of another site can neither start an export nor choose the addresses in it.
    reply = exports.client.post(
        "/api/v1/exports", json={}, headers={"origin": "http://example.invalid"}
    )
    assert reply.status_code == 403


def test_limits_end_an_export_with_a_reason(
    exports: Exports, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value, code in (
        ("MOST_BYTES", 10, "too_large"),
        ("SPARE_BYTES", 1 << 62, "disk_full"),
        ("MOST_COLUMNS", 10, "too_many_columns"),
    ):
        made = exports.ask(format="csv", items=exports.items()[:3])
        exports.claim()
        with monkeypatch.context() as patch:
            patch.setattr(export, name, value)
            with pytest.raises(export.Problem) as caught:
                exports.step(made)
        assert caught.value.body["error"]["code"] == code
        exports.world.pg.execute("UPDATE viewer.job SET state='failed'")


# Every column of the tables that the design marks for export: the place in a JSON row, or why not.
_LINK = "a row number, which leads to what the row holds"
_SAME = "the same as another field of the item"
MARKED = {
    "event": {
        **dict.fromkeys(("id", "recording_id", "protocol_id", "decoder_id"), f"no: {_LINK}"),
        **{name: name for name in ("sample_start", "freq_hz", "seconds", "bandwidth_hz", "snr_db")},
        **{name: name for name in ("level_db", "kind", "checked", "encrypted", "frame_type")},
        "t": "time",
        "uid": "no: the first half of the key",
        "xmin": "no: a PostgreSQL row version, private to the replica",
        "ctid": "no: a PostgreSQL row location, private to the replica",
        "event_key": "key",
        "event_key_bytes": "no: the binary storage of the public hexadecimal key",
        "fields": "fields",
        "raw": "raw_hex",
    },
    "protocol": {"id": f"no: {_LINK}", "name": "type", "family": "family", "title": "type_title"},
    "decoder": {"id": f"no: {_LINK}", "name": "decoder.name", "version": "decoder.version"},
    "batch": {
        **dict.fromkeys(("recording_id", "decoder_id"), f"no: {_LINK}"),
        **{name: f"decoder.{name}" for name in ("source_key", "copied", "rows")},
    },
    "recording": {
        "id": f"no: {_LINK}",
        "path": "no: a stored place",
        "receiver_profile_id": f"no: {_LINK}",
        "capture_pass_key": "no: a private reference to the capture run",
        "visit": "no: the recording's place within the capture run",
        "part": "no: the recording's place within a visit",
        "dropped": "no: sample loss for the whole recording",
        "span": f"no: {_SAME}",  # computed from recording.start and recording.seconds
        "centre_hz": "recording.centre_hz",
        **{name: f"recording.{name}" for name in ("uid", "radio", "stage", "start", "seconds")},
        "rate": "recording.rate_hz",
        "setup": "recording.setup",
    },
    "document": {
        **dict.fromkeys(("event_id", "id", "protocol_id"), f"no: {_LINK}"),
        **dict.fromkeys(("t", "freq_hz"), f"no: {_SAME}"),
        "part": "texts",
        "text": "texts.message",
        "text_hash": "no: made from the text",
    },
    "event_party": {
        **dict.fromkeys(("event_id", "party_id"), f"no: {_LINK}"),
        "role": "identities.role",
        "t": f"no: {_SAME}",
    },
    "party": {
        "id": f"no: {_LINK}",
        "scheme": "identities.scheme",
        "network": "no: internal party scope, public identities group by scheme and value",
        "value": "identities.value",
        "first_t": "identities.first_heard",
        "last_t": "identities.last_heard",
    },
    "call": {
        "event_id": f"no: {_LINK}",
        "mp3": "links.audio",
        "observed_encrypted": "no: reader observation for grouping, not the published event state",
        "observed_available": "no: original availability, not current audio access",
        "restricted": "no: grouping decision, not an additional public status",
        "historical_reason": "no: import provenance used by the historical filter",
        **{name: f"call.{name}" for name in ("status", "slot", "colour", "audio_seconds")},
    },
    "position": {
        "event_id": f"no: {_LINK}",
        "party_id": "position.sender.id",
        "t": "position.time",
        "geog": "position.latitude",
        "format": "position.format",
        **{name: f"position.{name}" for name in ("altitude_m", "speed_kmh", "course_deg")},
    },
    "measurement": {
        "event_id": f"no: {_LINK}",
        "t": f"no: {_SAME}",
        "name": "measurements",
        "party_id": "measurements.temperature.of.id",
        "unit": "measurements.temperature.unit",
        "value": "measurements.temperature.value",
    },
    "signal_group": {
        "id": f"no: {_LINK}",
        "label": "signal.group",
        "note": "signal.group_note",
    },
    "signal_shape": {
        **dict.fromkeys(("event_id", "group_id"), f"no: {_LINK}"),
        **{
            name: f"signal.{name}" for name in ("modulation", "symbol_rate", "deviation_hz", "sync")
        },
        **{name: f"signal.{name}" for name in ("frame_bits", "repeat_seconds", "detail", "layout")},
        **{name: f"signal.{name}" for name in ("occupied_hz", "line_hz", "evidence")},
    },
    "transcript": {
        "event_key": f"no: {_SAME}",
        "model": "transcripts",
        "text": "transcripts.example.text",
        **{name: f"transcripts.example.{name}" for name in ("version", "state", "language")},
        **{name: f"transcripts.example.{name}" for name in ("segments", "score", "failure")},
        **dict.fromkeys(("attempts", "priority", "loaded"), "no: how the text was loaded"),
        **dict.fromkeys(("settings", "run_started"), "no: of the whole run of the model"),
        **dict.fromkeys(("source", "digest"), "no: names the stored result"),
    },
    "harvest_transcript": {
        "event_key": f"no: {_SAME}",
        "body": "transcripts.all.text",
        "body_hash": "no: made from the text",
    },
    "import_run": {
        "source": "no: names the stored result",
        "run_id": f"no: {_LINK}",
        "details": "decoder.runs",
    },
    "conversations": {
        "id": "conversation.key",
        "protocol_id": f"no: {_LINK}",
        "start_utc": "conversation.start",
        **{name: f"conversation.{name}" for name in ("version", "reason", "uncertain")},
        "end_utc": "conversation.end",
    },
    "conversation_members": {
        "conversation": f"no: {_SAME}",
        "call": f"no: {_LINK}",
        **{name: f"conversation.{name}" for name in ("ordinal", "copy_of", "speaker")},
        "gap_seconds": "conversation.gap_seconds",
    },
    "conversation_limits": {"mode": f"no: {_SAME}", "seconds": "conversation.limit_seconds"},
    # Totals of everything that was ever heard. They are no part of a list of items.
    "activity_hour": dict.fromkeys(
        ("hour", "protocol_id", "freq_mhz", "kind", "events", "seconds"), "no: a total"
    ),
    "conversation_gaps": dict.fromkeys(("mode", "reason", "half_seconds", "total"), "no: a total"),
}


def _fill_every_column(pg: Any) -> None:
    """Give one or more rows a value in each column that the invented evening leaves empty."""
    pg.execute("UPDATE radio.recording SET stage='example',setup='{\"gain\":1}'")
    pg.execute("UPDATE radio.protocol SET title='Example'")
    pg.execute("UPDATE radio.position SET format='example'")
    pg.execute("UPDATE radio.signal_group SET note='example'")
    pg.execute(
        """UPDATE radio.signal_shape SET deviation_hz=1,sync='a5',frame_bits=8,repeat_seconds=2,
        detail='{"example":1}',occupied_hz=3,line_hz=4,layout='example',evidence='named'"""
    )
    pg.execute(
        """UPDATE radio.conversation_members m SET copy_of=(SELECT max(call)
        FROM radio.conversation_members),speaker='EX-1'"""
    )
    pg.execute("INSERT INTO radio.conversation_limits VALUES('dmr',9) ON CONFLICT DO NOTHING")
    calls = "FROM radio.event e WHERE kind='call' AND NOT encrypted ORDER BY id"
    pg.execute(
        f"""INSERT INTO radio.transcript(event_key,model,version,state,text,language,segments,score,
            attempts,priority,settings,run_started,loaded,source,digest)
        SELECT event_key,'example','1','done','said','en','[]',0.5,1,1,'{{}}',now(),now(),
            repeat('a',64),repeat('b',64) {calls} LIMIT 3"""
    )
    pg.execute(
        """UPDATE radio.transcript SET state='failed',text=NULL,failure='example'
        WHERE event_key=(SELECT min(event_key) FROM radio.transcript)"""
    )
    pg.execute(
        f"""INSERT INTO radio.document(event_id,part,t,freq_hz,protocol_id,text,text_hash)
        SELECT id,'transcript',t,freq_hz,protocol_id,'older text',md5('x')::uuid {calls}
        LIMIT 3 OFFSET 3 ON CONFLICT DO NOTHING"""
    )


def test_every_marked_column_is_exported(exports: Exports) -> None:
    pg = exports.world.pg
    there = dict(
        pg.execute(
            """SELECT table_name,array_agg(column_name::text) FROM information_schema.columns
            WHERE table_schema='radio' GROUP BY 1"""
        ).fetchall()
    )
    for name, columns in MARKED.items():
        assert set(there[name]) == set(columns), name
    _fill_every_column(pg)
    rows = exports.rows()
    # Export one canonical key, not a second representation or a capture reference.
    keys = pg.execute("SELECT encode(event_key_bytes,'hex') FROM radio.event ORDER BY 1").fetchall()
    assert sorted(row["key"] for row in rows) == [key for (key,) in keys]
    for row in rows:
        assert not {"event_key", "event_key_bytes", "xmin", "ctid"} & row.keys()
        assert (
            not {"receiver_profile_id", "capture_pass_key", "span", "visit", "part", "dropped"}
            & row["recording"].keys()
        )
    for name, columns in MARKED.items():
        for column, place in columns.items():
            if not place.startswith("no: "):
                assert any(_has(row, place.split(".")) for row in rows), (name, column, place)


def _has(value: Any, steps: list[str]) -> bool:
    if isinstance(value, list):
        return any(_has(one, steps) for one in value) if steps else True
    if steps:
        return isinstance(value, dict) and _has(value.get(steps[0]), steps[1:])
    return value is not None and value != {}


def test_the_guide_lists_every_field() -> None:
    """Each row of the tables in the guide starts with the columns that it explains."""
    cells = re.findall(r"^\| (`[^|]+) \|", DOCS.read_text(), re.MULTILINE)
    named = [name for cell in cells for name in re.findall(r"`([^`]+)`", cell)]
    fixed = [name for name in named if "NAME" not in name and "ROLE" not in name]
    assert sorted(fixed) == sorted(export.COLUMNS)


def _memory(pid: int) -> int:
    """MiB that a process has in memory now."""
    found = re.search(r"VmRSS:\s+(\d+) kB", Path(f"/proc/{pid}/status").read_text())
    assert found
    return int(found[1]) >> 10


@pytest.mark.skipif(not Path("/proc/self/status").exists(), reason="reads memory use from /proc")
@pytest.mark.parametrize("format_", ["csv", "json"])
def test_memory_stays_steady(exports: Exports, start: Callable, format_: str) -> None:
    """With fewer rows than the million of a run by hand, which also needs more time:

    EXPORT_ROWS=1000000 TEST_PARADEDB=1 python -m pytest -s -n 0 -k steady -o faulthandler_timeout=0
    """
    pg, many = exports.world.pg, int(os.getenv("EXPORT_ROWS", "30000"))
    pg.execute(
        """INSERT INTO radio.event(t,sample_start,freq_hz,uid,event_key_bytes,recording_id,protocol_id,
            decoder_id,kind,checked,encrypted,fields)
        SELECT t+n*interval '1 second',n,200000,left(k,32)::uuid,decode(k,'hex'),recording_id,protocol_id,
            decoder_id,kind,checked,n%%10=0,jsonb_build_object('n',n,'words',repeat('invented ',20))
        FROM (SELECT * FROM radio.event ORDER BY id LIMIT 1) e
        CROSS JOIN LATERAL (SELECT n,md5('a'||n)||md5('b'||n) AS k FROM generate_series(1,%s) n) x""",
        (many,),
    )
    (selection,) = pg.execute(
        "INSERT INTO viewer.selection(items) VALUES(%s) RETURNING id", (many,)
    ).fetchone()
    pg.execute(
        """INSERT INTO viewer.selection_item(selection,place,key,recording)
        SELECT %s,row_number() OVER (ORDER BY e.t DESC),e.event_key,r.uid
        FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id WHERE e.freq_hz=200000""",
        (selection,),
    )
    pg.execute("ANALYZE")
    made = exports.ask(format=format_, selection=str(selection))
    process = start()
    seen: list[tuple[float, int]] = []
    began = time.monotonic()
    while (found := exports.show(made))["state"] in ("waiting", "running"):
        seen.append((found["share"], _memory(process.pid)))
        assert time.monotonic() - began < 7200
        time.sleep(0.2)
    assert found["state"] == "done", found
    early = max(size for share, size in seen if share < 0.2)
    late = max(size for share, size in seen if share > 0.2)
    print(
        f"{many:,} rows, {found['bytes'] >> 20} MiB {format_} in {time.monotonic() - began:.0f} s;"
        f" memory {early} MiB in the first fifth and {late} MiB after it"
    )
    assert late < early + 60
    began = time.monotonic()
    reply = exports.client.head(found["file"])
    assert int(reply.headers["content-length"]) == found["bytes"]
    allowed = time.monotonic() - began
    # The item in the last place, so that the check has to look at all the others.
    pg.execute("UPDATE radio.event SET encrypted=true WHERE freq_hz=200000 AND sample_start=1")
    began = time.monotonic()
    reply = exports.client.get(found["file"])
    assert reply.status_code == 200, reply.text
    redacted = time.monotonic() - began
    print(f"the check takes {allowed:.1f} s to allow the file and {redacted:.1f} s to redact a row")
    path = exports.folder / f"{made['id']}.{format_}"
    with path.open(newline="") as file:
        if format_ == "csv":
            assert sum(1 for _ in csv.reader(file)) == many + 1
        else:
            lines = file.readlines()
            assert len(lines) == many + 3
            last = json.loads(lines[-2])
            assert last["encrypted"] and "n" not in last["fields"]


def _load_extra(exports: Exports, name: str, rows: list[tuple[str, dict[str, Any]]]) -> str:
    """Write one synthetic recording into the world and return its public recording id."""
    made = data.Recording(name, "EX-Receiver-9", datetime(2026, 4, 1, tzinfo=UTC), 433_000_000)
    for protocol, row in rows:
        second = row.pop("second")
        made.heard(protocol, second, **row)
    path = exports.world.folder / f"{name}.db"
    with listen_store.run(path, {}) as (db, run):
        listen_store.insert(db, run, data.AUDIO, made.rows, made.source)
    listen_search.sync(
        exports.world.pg,
        path,
        owner=digest(f"owner {name}"),
        part="events",
        digest=digest(name),
    )
    return made.source["uid"][:32]


def test_jsonl_is_one_object_per_line_and_redacts(exports: Exports) -> None:
    items = exports.items("p.name='pocsag'")[:8]
    assert len(items) == 8
    content, found = exports.binary("jsonl", items)
    assert found["format"] == "jsonl" and found["name"].endswith(".jsonl")
    assert content.endswith(b"\n")
    lines = content.decode().splitlines()
    assert len(lines) == len(items)
    rows = [json.loads(line) for line in lines]
    assert rows == json.loads(exports.write("json", items))["items"]
    reply = exports.client.get(found["file"])
    assert reply.headers["content-type"] == export.FORMATS["jsonl"]

    key = items[3]["key"]
    exports.world.pg.execute(
        "UPDATE radio.event SET raw=decode('5ec2e7','hex') WHERE event_key=%s", (key,)
    )
    content, found = exports.binary("jsonl", items)
    before = [json.loads(line) for line in content.decode().splitlines()]
    changed = next(row for row in before if row["key"] == key)
    assert changed["raw_hex"] == "5ec2e7" and changed["texts"].get("message")
    secret = changed["texts"]["message"]
    exports.world.pg.execute("UPDATE radio.event SET encrypted=true WHERE event_key=%s", (key,))
    reply = exports.client.get(found["file"])
    assert reply.status_code == 200 and len(reply.content) == found["bytes"]
    after = [json.loads(line) for line in reply.content.decode().splitlines()]
    assert len(after) == len(items)
    redacted = next(row for row in after if row["key"] == key)
    assert redacted["encrypted"] is True and redacted["raw_hex"] is None
    assert redacted["texts"] == {}
    assert secret not in reply.text and "5ec2e7" not in reply.text
    assert all(row == before[i] for i, row in enumerate(after) if row["key"] != key)


def _blocks(data: bytes) -> list[tuple[int, bytes]]:
    blocks = []
    pos = 0
    while pos < len(data):
        kind, total = struct.unpack_from("<II", data, pos)
        assert total >= 12 and total % 4 == 0
        assert struct.unpack_from("<I", data, pos + total - 4)[0] == total
        blocks.append((kind, data[pos + 8 : pos + total - 4]))
        pos += total
    assert pos == len(data)
    return blocks


def test_pcapng_blocks_link_types_and_skips_withheld(exports: Exports) -> None:
    cases = [
        ("ble-adv", 251, b"BLE-FRAME"),
        ("ieee802154", 195, b"IEEE-FRAME"),
        ("zigbee-subghz", 230, b"ZIGBEE-FRAME"),
        ("zwave", 261, b"ZWAVE-FRAME"),
        ("lora", 270, b"LORA-FRAME"),
        ("lorawan", 270, b"LORAWAN-FRAME"),
        ("meshtastic", 270, b"MESH-FRAME"),
        ("meshcore", 270, b"MESHCORE-FRAME"),
        ("aprs", 3, b"APRS-FRAME"),
        ("ax25", 3, b"AX25-FRAME"),
        ("packet-300", 3, b"PACKET-FRAME"),
        ("gsm", 101, b"GSM-FRAME"),
        ("tetra", 101, b"TETRA-FRAME"),
        ("dmr", 101, b"DMR-FRAME"),
        ("dect", 101, b"DECT-FRAME"),
    ]
    rows = []
    for i, (protocol, _, raw) in enumerate(cases):
        rows.append((protocol, {"second": 10 + i, "passed": True, "check": "example",
            "decoded": {"type": protocol, "frame_hex": raw.hex()}}))  # fmt: skip
    rows.append(("ble-adv", {"second": 50, "passed": True, "check": "example",
        "decoded": {"type": "adv"}}))  # fmt: skip
    secret = b"WITHHELD-SECRET"
    rows.append(("lora", {"second": 51, "passed": True, "check": "example",
        "decoded": {"type": "frame", "frame_hex": secret.hex()}}))  # fmt: skip
    recording = _load_extra(exports, "pcapng-frames", rows)
    exports.world.pg.execute(
        "UPDATE radio.event SET encrypted=true WHERE raw=decode(%s,'hex')", (secret.hex(),)
    )
    items = exports.items(f"r.uid='{recording}'")
    content, found = exports.binary("pcapng", items)
    assert found["format"] == "pcapng" and found["skipped"] == 2
    assert secret not in content
    blocks = _blocks(content)
    assert blocks[0][0] == 0x0A0D0D0A
    assert struct.unpack_from("<I", blocks[0][1], 0)[0] == 0x1A2B3C4D
    interfaces = [struct.unpack_from("<H", body, 0)[0] for kind, body in blocks if kind == 1]
    assert set(interfaces) == {251, 195, 230, 261, 270, 3, 101}
    packets: list[tuple[int, bytes, int]] = []
    for kind, body in blocks:
        if kind != 6:
            continue
        interface, high, low, caplen, origlen = struct.unpack_from("<IIIII", body, 0)
        assert caplen == origlen and caplen <= len(body) - 20
        data = body[20 : 20 + caplen]
        assert body[20 + caplen :] == b"\0" * (-caplen % 4)
        packets.append((interfaces[interface], data, (high << 32) | low))
    assert len(packets) == len(cases)
    assert all(stamp > 0 for _, _, stamp in packets)
    for protocol, linktype, raw in cases:
        matches = [data for kind, data, _ in packets if kind == linktype and raw in data]
        assert matches, (protocol, linktype)
        data = matches[0]
        if linktype == 101:
            assert data[0] >> 4 == 4 and data[9] == 17
            assert struct.unpack_from("!H", data, 22)[0] == 4729
            assert data[28] == 2 and data[29] == 4
            assert data[40] == (5 if protocol == "tetra" else 0)
            assert data.endswith(raw)
        elif linktype == 251:
            assert data == bytes.fromhex("d6be898e") + raw
        elif linktype == 270:
            assert data[:4] == b"\x00\x00\x00\x0f"
            assert data[15:] == raw
        else:
            assert data == raw


def test_pcapng_ble_access_address_and_payload(exports: Exports) -> None:
    pdu = bytes([0x00, 0x06]) + b"EX-ADV" + b"\x11\x22\x33"
    full = bytes.fromhex("d6be898e") + pdu
    other = b"IEEE-UNCHANGED"
    recording = _load_extra(
        exports,
        "pcapng-ble",
        [
            (
                "ble-adv",
                {
                    "second": 10,
                    "passed": True,
                    "decoded": {"type": "ADV_IND", "frame_hex": pdu.hex()},
                },
            ),
            (
                "ble-adv",
                {
                    "second": 20,
                    "passed": True,
                    "decoded": {"type": "ADV_IND", "frame_hex": full.hex()},
                },
            ),
            (
                "ieee802154",
                {
                    "second": 30,
                    "passed": True,
                    "decoded": {"type": "data", "frame_hex": other.hex()},
                },
            ),
        ],
    )
    content, found = exports.binary("pcapng", exports.items(f"r.uid='{recording}'"))
    assert found["skipped"] == 0
    blocks = _blocks(content)
    links = [struct.unpack_from("<H", body, 0)[0] for kind, body in blocks if kind == 1]
    packets: list[tuple[int, bytes]] = []
    for kind, body in blocks:
        if kind != 6:
            continue
        interface, _high, _low, caplen, origlen = struct.unpack_from("<IIIII", body, 0)
        assert caplen == origlen
        packets.append((links[interface], body[20 : 20 + caplen]))
    ble = [data for linktype, data in packets if linktype == 251]
    assert len(ble) == 2
    assert all(data == bytes.fromhex("d6be898e") + pdu for data in ble)
    assert all(data[:4] == bytes.fromhex("d6be898e") and data[4:] == pdu for data in ble)
    assert [data for linktype, data in packets if linktype == 195] == [other]


def test_pcapng_zwave_and_802154_link_types(exports: Exports) -> None:
    zwave = b"\x01\x02\x03\x04\x05"
    with_fcs = b"\x41\x88\x01\x02\x03\x04\x05\x06\x07\x08\x12\x34"
    without_fcs = b"\x41\x88\x01\x02\x03\x04\x05\x06\x07\x08"
    recording = _load_extra(
        exports,
        "pcapng-link-types",
        [
            (
                "zwave",
                {
                    "second": 10,
                    "passed": True,
                    "decoded": {"type": "home", "frame_hex": zwave.hex()},
                },
            ),
            (
                "ieee802154",
                {
                    "second": 20,
                    "passed": True,
                    "decoded": {"type": "data", "frame_hex": with_fcs.hex()},
                },
            ),
            (
                "zigbee-subghz",
                {
                    "second": 30,
                    "passed": True,
                    "decoded": {"type": "SUN-FSK PHY header", "frame_hex": without_fcs.hex()},
                },
            ),
        ],
    )
    content, found = exports.binary("pcapng", exports.items(f"r.uid='{recording}'"))
    assert found["skipped"] == 0
    blocks = _blocks(content)
    links = [struct.unpack_from("<H", body, 0)[0] for kind, body in blocks if kind == 1]
    assert {195, 230, 261} <= set(links)
    packets: list[tuple[int, bytes]] = []
    for kind, body in blocks:
        if kind != 6:
            continue
        interface, _high, _low, caplen, origlen = struct.unpack_from("<IIIII", body, 0)
        assert caplen == origlen
        packets.append((links[interface], body[20 : 20 + caplen]))
    assert (261, zwave) in packets
    assert (195, with_fcs) in packets
    assert (230, without_fcs) in packets


def test_pcapng_tetra_gsmtap_subtypes(exports: Exports) -> None:
    bsch = b"TETRA-BSCH-FRAME"
    aach = b"TETRA-AACH-FRAME"
    sch_hd = b"TETRA-SCH-HD-FRAME"
    sch_f = b"TETRA-SCH-F-FRAME"
    gsm = b"GSM-FRAME"
    recording = _load_extra(
        exports,
        "pcapng-tetra-subtypes",
        [
            (
                "tetra",
                {
                    "second": 10,
                    "passed": True,
                    "decoded": {"type": "sync", "variant": "bsch", "frame_hex": bsch.hex()},
                },
            ),
            (
                "tetra",
                {
                    "second": 20,
                    "passed": True,
                    "decoded": {
                        "type": "access-assign",
                        "variant": "aach",
                        "frame_hex": aach.hex(),
                    },
                },
            ),
            (
                "tetra",
                {
                    "second": 30,
                    "passed": True,
                    "decoded": {"type": "sysinfo", "variant": "sch-hd", "frame_hex": sch_hd.hex()},
                },
            ),
            (
                "tetra",
                {
                    "second": 40,
                    "passed": True,
                    "decoded": {"type": "d-info", "variant": "sch-f", "frame_hex": sch_f.hex()},
                },
            ),
            (
                "gsm",
                {
                    "second": 50,
                    "passed": True,
                    "decoded": {"type": "gsm", "frame_hex": gsm.hex()},
                },
            ),
        ],
    )
    content, found = exports.binary("pcapng", exports.items(f"r.uid='{recording}'"))
    assert found["skipped"] == 0
    blocks = _blocks(content)
    links = [struct.unpack_from("<H", body, 0)[0] for kind, body in blocks if kind == 1]
    packets: list[bytes] = []
    for kind, body in blocks:
        if kind != 6:
            continue
        interface, _high, _low, caplen, origlen = struct.unpack_from("<IIIII", body, 0)
        assert links[interface] == 101 and caplen == origlen
        packets.append(body[20 : 20 + caplen])
    for payload, gsmtap_type, subtype in [
        (bsch, 5, 0x01),
        (aach, 5, 0x02),
        (sch_hd, 5, 0x04),
        (sch_f, 5, 0x05),
        (gsm, 1, 0x00),
    ]:
        packet = next(data for data in packets if data.endswith(payload))
        assert packet[28] == 2 and packet[29] == 4
        assert packet[30] == gsmtap_type and packet[40] == subtype
        assert packet[44:] == payload


def test_pcapng_loratap_header_and_payload(exports: Exports) -> None:
    mesh = b"\x14MESH-PAYLOAD"
    lora = b"\x08LORA-PAYLOAD"
    missing = b"NO-FREQUENCY-PAYLOAD"
    recording = _load_extra(
        exports,
        "pcapng-loratap",
        [
            (
                "meshtastic",
                {
                    "second": 10,
                    "passed": True,
                    "snr_db": 8.5,
                    "decoded": {
                        "type": "PHY frame",
                        "frame_hex": mesh.hex(),
                        "bandwidth_hz": 125_000,
                        "factor": 9,
                        "coding_rate": "4/5",
                        "sync": "0x2b",
                        "symbol_rate": 244.140625,
                    },
                },
            ),
            (
                "lora",
                {
                    "second": 20,
                    "passed": True,
                    "snr_db": -5.25,
                    "decoded": {
                        "type": "PHY frame",
                        "frame_hex": lora.hex(),
                        "bandwidth_hz": 250_000,
                        "factor": 8,
                        "sync": "0x12",
                    },
                },
            ),
            (
                "lora",
                {
                    "second": 30,
                    "passed": True,
                    "decoded": {
                        "type": "PHY frame",
                        "frame_hex": missing.hex(),
                        "bandwidth_hz": 500_000,
                        "factor": 7,
                    },
                },
            ),
        ],
    )
    exports.world.pg.execute(
        "UPDATE radio.event SET freq_hz=0 WHERE raw=decode(%s,'hex')", (missing.hex(),)
    )
    content, found = exports.binary("pcapng", exports.items(f"r.uid='{recording}'"))
    assert found["skipped"] == 1 and missing not in content
    blocks = _blocks(content)
    links = [struct.unpack_from("<H", body, 0)[0] for kind, body in blocks if kind == 1]
    assert 270 in links
    packets: list[bytes] = []
    for kind, body in blocks:
        if kind != 6:
            continue
        interface, _high, _low, caplen, origlen = struct.unpack_from("<IIIII", body, 0)
        assert links[interface] == 270 and caplen == origlen
        packets.append(body[20 : 20 + caplen])
    assert len(packets) == 2
    for payload, bandwidth, spreading, snr, sync in [
        (mesh, 1, 9, 34, 0x2B),
        (lora, 2, 8, 235, 0x12),
    ]:
        packet = next(data for data in packets if data.endswith(payload))
        assert len(packet) == 15 + len(payload)
        version, padding, length, frequency, bw, sf, prssi, mrssi, crssi, snr_byte, sync_byte = (
            struct.unpack(">BBHIBBBBBBB", packet[:15])
        )
        assert (version, padding, length) == (0, 0, 15)
        assert (frequency, bw, sf) == (433_000_000, bandwidth, spreading)
        assert (prssi, mrssi, crssi) == (255, 255, 255)
        assert (snr_byte, sync_byte) == (snr, sync)
        assert packet[15:] == payload


def test_pcapng_refuses_a_row_that_turns_encrypted(exports: Exports) -> None:
    raw = b"PCAPNG-CLEAR-FRAME"
    recording = _load_extra(
        exports,
        "pcapng-redact",
        [
            (
                "aprs",
                {
                    "second": 1,
                    "passed": True,
                    "check": "example",
                    "decoded": {"type": "aprs", "frame_hex": raw.hex()},
                },
            )
        ],
    )
    items = exports.items(f"r.uid='{recording}'")
    content, found = exports.binary("pcapng", items)
    assert raw in content
    exports.world.pg.execute("UPDATE radio.event SET encrypted=true")
    reply = exports.client.get(found["file"])
    assert reply.status_code == 410
    assert reply.json()["error"]["code"] == "no_file"
    assert raw not in reply.content


def test_packet_filters_freeze_and_export_full_rows(exports: Exports) -> None:
    recording = _load_extra(
        exports,
        "packet-export",
        [
            (
                "ax25",
                {
                    "second": 10,
                    "passed": True,
                    "check": "example",
                    "decoded": {
                        "type": "UI",
                        "source": "EX01",
                        "destination": "EX02",
                        "path": ["EX03"],
                        "frame_hex": "aabbccdd",
                        "protection": "obfuscated",
                        "parties": [
                            {"scheme": "callsign", "role": "sender", "value": "EX01"},
                            {"scheme": "callsign", "role": "receiver", "value": "EX02"},
                        ],
                        "measurements": [{"name": "level", "unit": "dB", "value": 3}],
                    },
                },
            ),
            (
                "ax25",
                {
                    "second": 20,
                    "passed": True,
                    "check": "example",
                    "decoded": {
                        "type": "UI",
                        "source": "EX04",
                        "destination": "EX05",
                        "frame_hex": "eeff0011",
                        "parties": [{"scheme": "callsign", "role": "sender", "value": "EX04"}],
                    },
                },
            ),
        ],
    )
    reply = exports.client.post("/api/v1/exports/packets", json={"type": "ax25"})
    assert reply.status_code == 200, reply.text
    frozen = reply.json()
    assert frozen["items"] == 2 and frozen["selection"]
    made = exports.ask(format="json", selection=frozen["selection"])
    exports.claim()
    rows = json.loads(exports.finish(made))["items"]
    assert len(rows) == 2
    assert {row["recording"]["uid"] for row in rows} == {recording}
    for row in rows:
        assert row["raw_hex"] in {"aabbccdd", "eeff0011"}
        assert row["fields"]["decoded"]["type"] == "UI"
        assert row["encrypted"] is False
        assert row["identities"]
        assert "key" in row and row["kind"] in {"message", "frame"}
    first = next(row for row in rows if row["raw_hex"] == "aabbccdd")
    assert first["fields"]["decoded"]["protection"] == "obfuscated"
    assert first["measurements"]["level"]["value"] == 3
    assert {one["value"] for one in first["identities"]} == {"EX01", "EX02"}
    assert exports.client.post("/api/v1/exports/packets", json={"nope": "x"}).status_code == 400


def test_packet_export_applies_protection_filter(exports: Exports) -> None:
    tiers = {
        "clear": {"type": "UI", "source": "EX-Clear"},
        "default_key": {
            "type": "UI", "source": "EX-Default", "protected": True, "key_source": "default",
        },
        "obfuscated": {"type": "UI", "source": "EX-Obfuscated", "protection": "obfuscated"},
        "scrambled": {"type": "UI", "source": "EX-Scrambled", "protection": "scrambled"},
        "access_restricted": {
            "type": "UI", "source": "EX-Access", "access_restricted": True,
        },
        "encrypted": {
            "type": "UI", "source": "EX-Sealed", "protected": True, "encrypted": True,
            "header_only": True,
        },
    }  # fmt: skip
    _load_extra(
        exports,
        "packet-export-protection",
        [
            ("ax25", {"second": 10 + index, "passed": True, "check": "example", "decoded": decoded})
            for index, decoded in enumerate(tiers.values())
        ],
    )
    for tier in tiers:
        listed = exports.client.get("/api/v1/packets", params={"type": "ax25", "protection": tier})
        assert listed.status_code == 200, listed.text
        shown = listed.json()["items"]
        assert [row["protection"] for row in shown] == [tier]
        reply = exports.client.post(
            "/api/v1/exports/packets", json={"type": "ax25", "protection": tier}
        )
        assert reply.status_code == 200, reply.text
        frozen = reply.json()
        assert frozen["items"] == len(shown) == 1
        made = exports.ask(format="json", selection=frozen["selection"])
        assert exports.claim() == UUID(made["id"])
        rows = json.loads(exports.finish(made))["items"]
        assert [row["key"] for row in rows] == [row["key"] for row in shown]
        assert [row["protection"] for row in rows] == [tier]
        if tier == "default_key":
            assert rows[0]["key_source"] == "default"
        if tier == "encrypted":
            assert rows[0]["header_only"] is True
    bad = exports.client.post(
        "/api/v1/exports/packets", json={"type": "ax25", "protection": "weak"}
    )
    assert bad.status_code == 400


def test_packet_export_matches_list_for_every_screen_filter(exports: Exports) -> None:
    _load_extra(
        exports,
        "packet-export-filters",
        [
            (
                "meshtastic",
                {
                    "second": 10,
                    "passed": True,
                    "check": "example",
                    "snr_db": 14,
                    "decoded": {
                        "type": "PHY frame",
                        "source": "EX-MS1",
                        "destination": "EX-MS2",
                        "portnum": 3,
                        "hop_limit": 2,
                        "text": "Example mesh text",
                        "frame_hex": "aabbcc",
                    },
                    "parties": [
                        {"scheme": "meshtastic", "value": "EX-MS1", "role": "sender"},
                        {"scheme": "meshtastic", "value": "EX-MS2", "role": "receiver"},
                    ],
                    "measurements": [{"name": "temperature_C", "unit": "°C", "value": 21.5}],
                },
            ),
            (
                "ramses2",
                {
                    "second": 20,
                    "passed": True,
                    "check": "example",
                    "snr_db": 8,
                    "decoded": {"opcode": "02", "addresses": ["EX-A"], "variant": "sum-zero"},
                    "parties": [{"scheme": "ramses2", "value": "EX-A", "role": "address-0"}],
                },
            ),
            (
                "zwave",
                {
                    "second": 30,
                    "passed": True,
                    "check": "example",
                    "snr_db": 20,
                    "decoded": {"home": "01020304", "source": 1, "destination": 5},
                    "parties": [{"scheme": "zwave", "value": "01020304/1", "role": "sender"}],
                },
            ),
        ],
    )
    cases = [
        {"type": "meshtastic", "q": "Example mesh"},
        {"type": "meshtastic", "id": "EX-MS1"},
        {"type": "meshtastic", "id": "meshtastic::EX-MS1"},
        {"type": "zwave", "snr_min": "19"},
        {"type": "ramses2", "field.opcode": "02"},
        {"type": "meshtastic", "field.portnum": "3"},
        {"type": "meshtastic", "field.hop_limit>=": "2"},
        {"type": "zwave", "field.home": "01020304"},
        {"type": "ramses2", "field.addresses": "EX-A"},
        {"type": "meshtastic", "protection": "clear"},
    ]
    document = exports.client.get("/api/v1/openapi.json").json()
    schema = document["paths"]["/api/v1/exports/packets"]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]
    validator = Draft202012Validator(document).evolve(schema=schema)
    for filters in cases:
        validator.validate(filters)
        listed = exports.client.get("/api/v1/packets", params=filters)
        assert listed.status_code == 200, listed.text
        shown = listed.json()["items"]
        assert shown, f"{filters} should match an invented packet"
        reply = exports.client.post("/api/v1/exports/packets", json=filters)
        assert reply.status_code == 200, reply.text
        frozen = reply.json()
        assert frozen["items"] == len(shown), filters
        made = exports.ask(format="json", selection=frozen["selection"])
        assert exports.claim() == UUID(made["id"])
        rows = json.loads(exports.finish(made))["items"]
        assert [row["key"] for row in rows] == [row["key"] for row in shown]
    assert not validator.is_valid({"nope": "x"})
    for bad in (
        {"snr_min": "nan"},
        {"field.bad name": "1"},
        {"field.hop_limit>=": "many"},
        {"field.": "1"},
        {"field.opcode": ""},
    ):
        assert exports.client.post("/api/v1/exports/packets", json=bad).status_code == 400, bad
