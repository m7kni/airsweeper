"""The search service against a plain check of every single item. All rows are invented.

"Item" below holds what the database has of one item, and CASES says in Python what each filter
means. So the two sides share no SQL.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import combinations
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from psycopg import AsyncCursor

from airsweeper import cli
from airsweeper.config import load as load_config
from airsweeper.viewer.settings import resolve
from tests.viewer import data
from tests.viewer.data import servers
from tests.viewer.test_edits import World, change
from tests.viewer.test_refresh import catch_up, faint, follow_edits, frames_for_many, load, remove

HOUR = timedelta(hours=1)
NOON = datetime(2025, 10, 27, 12, tzinfo=UTC)
EDGE = 160_000_000


def extra() -> data.Recording:
    """Words with inner punctuation, nested fields, and items on the edges of a band."""
    made = data.Recording("extra", "EX-Receiver-3", NOON, EDGE)
    texts = ("EX-10 calls", "EX-101 calls", "EX/10 calls", "EX.10 calls", "EX 10 calls")
    for i, text in enumerate((*texts, "version 1.5 of it", "a kettel is blue", "kettle blue")):
        made.heard("example", 10 + i, decoded={"text": text, "header": {"length": i}})
    for i, value in enumerate((4, "4", 4.5, [4, 5], True, "true", 5)):
        # A frame, because it has no text.
        made.heard("example", 100 + i, decoded={"type": "state", "opcode": value})
    for i in range(3):
        made.heard(
            "example", 200 + i, channel=i, decoded={"text": f"Edge {i}"}, snr_db=29.9 + i / 10
        )
    made.heard("Example-Mixed", 250, decoded={"text": "a kettle in capitals"})
    for i in range(2):
        made.add(
            "calls", "dmr", 300 + i, slot=1, code="CC 7", source=f"EX-7{i}", seconds=3, status="ok",
            talkgroup="EX-TG7", group=True, file=f"ex-extra-{i}.mp3",
        )  # fmt: skip
    return made


@dataclass
class Item:
    key: str
    recording: UUID
    uid: UUID
    t: datetime
    values: dict[str, Any]
    who: set[tuple[str, str, str]]  # role, scheme, value
    said: dict[str, list[str]]  # text by place
    edits: list[tuple[str, str, Any]] = field(default_factory=list)

    @property
    def fields(self) -> dict[str, Any]:
        own = self.values["fields"] or {}
        return own | (own["decoded"] if isinstance(own.get("decoded"), dict) else {})

    def has(self, kind: str, subject: str = "") -> bool:
        return any(one[0] == kind and subject in ("", one[1]) for one in self.edits)

    def word(self, text: str, *places: str) -> bool:
        exact = re.compile(rf"(?<![^\W_]){re.escape(text)}(?![^\W_])", re.IGNORECASE)
        for place, texts in self.said.items():
            if (not places or place in places) and any(exact.search(one) for one in texts):
                return True
        return not places and any(value.lower() == text.lower() for _, _, value in self.who)

    def named(self, value: str, scheme: str = "", *roles: str) -> bool:
        return any(
            v == value and scheme in ("", s) and (not roles or r in roles) for r, s, v in self.who
        )


def every_item(world: World) -> list[Item]:
    items = {}
    for number, key, recording, uid, t, audio, *values in world.pg.execute(
        """SELECT e.id,e.event_key,r.uid,e.uid,e.t,c.mp3,e.freq_hz,e.kind::text,p.name,p.title,p.family,
            e.checked::text,e.encrypted,r.radio,d.name,d.version,e.frame_type,e.snr_db,e.level_db,
            e.bandwidth_hz,e.seconds,e.fields,h.modulation,h.symbol_rate,g.label
        FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
        JOIN radio.decoder d ON d.id=e.decoder_id LEFT JOIN radio.protocol p ON p.id=e.protocol_id
        LEFT JOIN radio.call c ON c.event_id=e.id LEFT JOIN radio.signal_shape h ON h.event_id=e.id
        LEFT JOIN radio.signal_group g ON g.id=h.group_id"""
    ):
        names = """freq kind type title family checked encrypted receiver decoder version frame_type
            snr level width seconds fields modulation symbol_rate group"""
        row = dict(zip(names.split(), values, strict=True)) | {"audio": audio}
        said = {"type": [one for one in (row["title"], row["type"], row["family"]) if one]}
        items[number] = Item(key, recording, uid, t, row, set(), said)
    for number, role, scheme, value in world.pg.execute(
        "SELECT event_id,role,scheme,value FROM radio.event_party JOIN radio.party ON id=party_id"
    ):
        items[number].who.add((role, scheme, value))
    names = {
        subject: value["name"] if isinstance(value, dict) else value
        for subject, value in world.pg.execute(
            "SELECT subject,value FROM viewer.edit WHERE kind='name'"
        )
    }
    for number, text in world.pg.execute(
        "SELECT event_id,text FROM radio.document WHERE part='message'"
    ):
        items[number].said["text"] = [text]
    for key, text in world.pg.execute("SELECT event_key,text FROM radio.transcript"):
        for item in items.values():
            if item.key == key:
                item.said.setdefault("said", []).append(text)
    by_place = {(item.key, item.recording): item for item in items.values()}
    for key, recording, kind, subject, value in world.pg.execute(
        """SELECT i.key,i.recording,e.kind,coalesce(t.name,e.subject),e.value FROM viewer.edit e
        JOIN viewer.item i ON i.id=e.item LEFT JOIN viewer.tag t ON t.id::text=e.subject"""
    ):
        by_place[key, recording].edits.append((kind, subject, value))
    for item in items.values():
        for kind, subject, value in item.edits:
            place = {"tag": "tag", "note": "note", "correction": "correction"}.get(kind)
            if place:
                item.said.setdefault(place, []).append(subject if kind == "tag" else str(value))
        found = [names[f"{s}::{v}"] for _, s, v in item.who if f"{s}::{v}" in names]
        if found:
            item.said["name"] = found
        if item.values["encrypted"]:
            item.said.pop("text", None)
            item.said.pop("said", None)
    return sorted(items.values(), key=lambda i: (i.t, i.uid, i.recording), reverse=True)


def made_world(folder: Path, pg: Any, dsn: str) -> World:
    pg.execute("CREATE ROLE example_read LOGIN; CREATE ROLE example_edit LOGIN")
    pg.execute("GRANT CREATE ON DATABASE postgres TO example_edit")
    for name in ("read", "edit"):
        path = folder / f"{name}.dsn"
        path.write_text(dsn.replace("user=postgres", f"user=example_{name}"))
        path.chmod(0o600)
    config = folder / "viewer.toml"
    config.write_text("[viewer]\nread_dsn_file='read.dsn'\nedit_dsn_file='edit.dsn'\n")
    world = World(pg, folder, config, resolve(load_config(config).viewer, folder))
    world.build()
    assert cli.main(["viewer", "migrate", "--config", str(config)]) == cli.OK
    return world


def transcribe(world: World, key: str, model: str, text: str) -> None:
    world.pg.execute(
        """INSERT INTO radio.transcript(event_key,model,version,state,text,attempts,priority,settings,
            run_started,source,digest) VALUES(%s,%s,'1','done',%s,1,1,'{}',now(),'example','example')""",
        (key, model, text),
    )


def edit(world: World) -> None:
    """Every kind of edit, on a message, a call, a frame and a signal."""
    client = world.browser()
    pick = lambda where: [
        {"key": key, "recording": uid.hex}
        for key, uid in world.pg.execute(
            f"""SELECT e.event_key,r.uid FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
            LEFT JOIN radio.document d ON d.event_id=e.id AND d.part='message' WHERE {where}
            ORDER BY e.t DESC,e.uid LIMIT 1"""
        )
    ]
    message, frame = pick("d.text LIKE 'Test 7:%'"), pick("e.frame_type='registration'")
    signal, call = (
        pick("e.kind='signal'"),
        pick("e.kind='call' AND NOT e.encrypted AND r.radio='EX-Receiver-1'"),
    )
    state = pick("e.fields->'decoded'->>'opcode'='5'")
    made: list[tuple[str, Any, list[dict[str, str]], dict[str, Any]]] = [
        ("tag", True, message + frame, {"tag": "Not right"}),
        ("tag", True, message + signal, {"tag": "seen"}),
        ("note", "ask about the parasol", signal, {}),
        ("note", "a routine parasol", frame, {}),
        ("favourite", True, call, {}),
        ("correction", 77, state, {"subject": "opcode"}),
        ("correction", "umbrella", message, {"subject": "text"}),
        ("name", "Bus depot", [], {"subject": "dmr-radio::EX-101"}),
    ]
    for kind, value, items, more in made:
        change(client, kind, value, items=items, **more)
    transcribe(world, call[0]["key"], "model-a", "bring the lantern")
    transcribe(world, call[0]["key"], "model-b", "ring the lantern")
    catch_up(world)
    follow_edits(world)


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> Iterator[World]:
    if os.getenv("TEST_PARADEDB") != "1":
        pytest.skip("set TEST_PARADEDB=1 with Docker and the search extra")
    folder = tmp_path_factory.mktemp("search")
    folder.chmod(0o700)
    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
        made = made_world(folder, pg, dsn)
        for recording in (*data.recordings(), faint(), frames_for_many(), extra()):
            load(made, recording)
        edit(made)
        yield made
        for client in made.clients:
            client.__exit__(None, None, None)


@pytest.fixture(scope="module")
def client(world: World) -> Any:
    return world.browser()


@pytest.fixture(scope="module")
def items(world: World) -> list[Item]:
    return every_item(world)


def ask(client: Any, path: str = "", status: int = 200, **params: Any) -> dict[str, Any]:
    if isinstance(params.get("filter"), dict):
        params["filter"] = json.dumps(params["filter"])
    reply = client.get(f"/api/v1/search{path}", params=params)
    assert reply.status_code == status, reply.text
    return reply.json()


def everything(client: Any, **params: Any) -> list[dict[str, Any]]:
    """Every page of a search."""
    found: list[dict[str, Any]] = []
    after: dict[str, Any] = {}
    for _ in range(200):
        page = ask(client, limit=200, **params, **after)
        found += page["items"]
        if not page["after"]:
            assert page["complete"]
            return found
        after = {"after": page["after"]}
    raise AssertionError("the list does not end")


def places(rows: list[dict[str, Any]]) -> list[tuple[str, str]]:
    return [(row["key"], row["recording"]) for row in rows]


def total(client: Any, **params: Any) -> dict[str, Any]:
    after: dict[str, Any] = {}
    for _ in range(200):
        found = ask(client, "/count", **params, **after)
        if found["state"] != "working":
            return found
        after = {"after": found["after"]}
    raise AssertionError("the count does not end")


def stamp(t: datetime) -> str:
    return t.isoformat().replace("+00:00", "Z")


def number(value: Any, wanted: str) -> bool:
    """Whether a decoder's value is what was typed. A list holds each of its values."""
    if isinstance(value, list):
        return any(number(one, wanted) for one in value)
    return (json.dumps(value) if not isinstance(value, str) else value) == wanted


SPAN = (datetime(2025, 10, 25, 23, 20, tzinfo=UTC), datetime(2025, 10, 26, 4, 10, tzinfo=UTC))
Fits = Callable[[Item], bool]
CASES: dict[str, tuple[dict[str, Any], Fits]] = {
    "word": ({"words": [{"text": "kettle"}]}, lambda i: i.word("kettle")),
    "phrase": ({"words": [{"text": "blue kettle"}]}, lambda i: i.word("blue kettle")),
    "word with a dash": ({"words": [{"text": "EX-10"}]}, lambda i: i.word("EX-10")),
    "word that is a name": ({"words": [{"text": "EX-101"}]}, lambda i: i.word("EX-101")),
    "word in a note": (
        {"words": [{"text": "parasol", "place": "note"}]},
        lambda i: i.word("parasol", "note"),
    ),
    "word anywhere in the edits": ({"words": [{"text": "parasol"}]}, lambda i: i.word("parasol")),
    "word in a correction": ({"words": [{"text": "umbrella"}]}, lambda i: i.word("umbrella")),
    "word in a transcript": ({"words": [{"text": "lantern"}]}, lambda i: i.word("lantern")),
    "word in a name": ({"words": [{"text": "depot"}]}, lambda i: i.word("depot")),
    "identity": (
        {"identities": [{"id": "dmr-radio::EX-101"}]},
        lambda i: i.named("EX-101", "dmr-radio"),
    ),
    "identity on any system": ({"identities": [{"value": "EX-101"}]}, lambda i: i.named("EX-101")),
    "identity with a role": (
        {"identities": [{"value": "EX-TG7"}], "roles": ["group"]},
        lambda i: i.named("EX-TG7", "", "group"),
    ),
    "frequency": ({"frequencies": [{"hz": 150012500}]}, lambda i: i.values["freq"] == 150012500),
    "frequency with a tolerance": (
        {"frequencies": [{"hz": 150006250, "tolerance": 6250}]},
        lambda i: 150_000_000 <= i.values["freq"] <= 150012500,
    ),
    "band": (
        {"frequencies": [{"low": 160_000_000, "high": 160_025_000}, {"low": 433e6, "high": 434e6}]},
        lambda i: (
            160_000_000 <= i.values["freq"] < 160_025_000 or 433e6 <= i.values["freq"] < 434e6
        ),
    ),
    "type": ({"types": ["dmr"]}, lambda i: i.values["type"] == "dmr"),
    "kind": ({"kinds": ["call", "signal"]}, lambda i: i.values["kind"] in ("call", "signal")),
    "frames": ({"kinds": ["frame"]}, lambda i: i.values["kind"] == "frame"),
    "passed": ({"checks": ["passed"]}, lambda i: i.values["checked"] == "passed"),
    "failed": ({"checks": ["failed"]}, lambda i: i.values["checked"] == "failed"),
    "no check": ({"checks": ["none"]}, lambda i: i.values["checked"] == "none"),
    "receiver": (
        {"receivers": ["EX-Receiver-2"]},
        lambda i: i.values["receiver"] == "EX-Receiver-2",
    ),
    "decoder": (
        {"decoders": ["example-dmr/1"]},
        lambda i: (i.values["decoder"], i.values["version"]) == ("example-dmr", "1"),
    ),
    "frame type": (
        {"frame_types": ["registration"], "routine": True},
        lambda i: i.values["frame_type"] == "registration",
    ),
    "modulation": ({"modulations": ["fsk"]}, lambda i: i.values["modulation"] == "fsk"),
    "signal group": ({"signal_groups": ["EX-U9"]}, lambda i: i.values["group"] == "EX-U9"),
    "encrypted": ({"encrypted": True}, lambda i: i.values["encrypted"]),
    "not encrypted": ({"encrypted": False}, lambda i: not i.values["encrypted"]),
    "routine frames too": ({"routine": True}, lambda i: True),
    "strong": ({"snr_db": {"low": 30}}, lambda i: (i.values["snr"] or -99) >= 30),
    "level": (
        {"level_db": {"above": -70, "upto": -60}},
        lambda i: i.values["level"] is not None and -70 < i.values["level"] <= -60,
    ),
    "width": (
        {"width_hz": {"low": 9100, "high": 9400}},
        lambda i: i.values["width"] is not None and 9100 <= i.values["width"] < 9400,
    ),
    "length": (
        {"seconds": {"above": 3, "high": 4}},
        lambda i: i.values["seconds"] is not None and 3 < i.values["seconds"] < 4,
    ),
    "time": (
        {"from": stamp(SPAN[0]), "to": stamp(SPAN[1])},
        lambda i: SPAN[0] <= i.t < SPAN[1],
    ),
    "field": (
        {"fields": [{"name": "opcode", "value": "4"}], "routine": True},
        lambda i: number(i.fields.get("opcode"), "4"),
    ),
    "corrected field": (
        {"fields": [{"name": "opcode", "value": "77"}], "routine": True},
        lambda i: ("correction", "opcode", 77) in i.edits,
    ),
    "nested field": (
        {"fields": [{"name": "header.length", "value": 3}]},
        lambda i: (i.fields.get("header") or {}).get("length") == 3,
    ),
    "colour": (
        {"fields": [{"name": "colour", "value": "7"}]},
        lambda i: i.fields.get("code") == "CC 7" or number(i.fields.get("colour"), "7"),
    ),
    "symbol rate": (
        {"fields": [{"name": "symbol_rate", "value": "1200"}]},
        lambda i: i.values["symbol_rate"] == 1200 or number(i.fields.get("symbol_rate"), "1200"),
    ),
    "tag": ({"tags": ["not right"]}, lambda i: i.has("tag", "Not right")),
    "two tags": (
        {"tags": ["not right", "seen"]},
        lambda i: i.has("tag", "Not right") and i.has("tag", "seen"),
    ),
    "has a note": ({"has": ["note"]}, lambda i: i.has("note")),
    "has a favourite": ({"has": ["favourite"]}, lambda i: i.has("favourite")),
    "has a correction": ({"has": ["correction"]}, lambda i: i.has("correction")),
    "has audio": ({"has": ["audio"]}, lambda i: bool(i.values["audio"])),
}


def shown(given: dict[str, Any], item: Item) -> bool:
    """A routine frame shows only when it is asked for, or when the owner edited it."""
    if item.values["kind"] != "frame" or given.get("kinds") or given.get("routine"):
        return True
    special = given.keys() & {"words", "identities", "tags"} or set(given.get("has", ())) - {
        "audio"
    }
    return bool(item.edits and special)


def expected(items: list[Item], given: dict[str, Any], *fits: Fits) -> list[tuple[str, str]]:
    return [
        (i.key, i.recording.hex) for i in items if shown(given, i) and all(one(i) for one in fits)
    ]


@pytest.mark.parametrize("order", ["newest", "oldest", "strongest", "frequency", "longest"])
def test_search_order(client: Any, items: list[Item], order: str) -> None:
    matching = [item for item in items if shown({}, item)]
    if order == "oldest":
        matching.reverse()
    elif order != "newest":
        field = {"strongest": "snr", "frequency": "freq", "longest": "seconds"}[order]
        matching.sort(
            key=lambda item: (
                item.values[field] is None,
                (item.values[field] or 0) * (1 if order == "frequency" else -1),
            )
        )
    wanted = expected(matching, {})
    first = ask(client, sort=order, limit=7)
    assert first["after"]
    other = "oldest" if order == "newest" else "newest"
    ask(client, status=409, after=first["after"], sort=other)
    second = ask(client, sort=order, limit=7, after=first["after"])
    assert places(first["items"] + second["items"]) == wanted[:14]
    assert places(everything(client, sort=order)) == wanted
    ask(client, sort="unknown", status=400)


@pytest.mark.parametrize("name", CASES)
def test_each_filter_alone(client: Any, items: list[Item], name: str) -> None:
    given, fits = CASES[name]
    wanted = expected(items, given, fits)
    assert wanted
    assert places(everything(client, filter=given)) == wanted
    assert total(client, filter=given) == {"count": len(wanted), "state": "exact", "after": None}
    hidden = [i for i in items if fits(i) and not shown(given, i)]
    left_out = total(client, filter=given, routine="")
    assert left_out == {"count": len(hidden), "state": "exact", "after": None}
    body = {"filter": given}
    frozen = client.post("/api/v1/search/freeze", json=body).json()
    assert frozen["items"] == len(wanted)


@pytest.mark.parametrize(
    ("query", "positive", "reject"),
    [
        ('tag:seen -tag:"Not right"', "tag:seen", 'tag:"Not right"'),
        ("kettle -type:POCSAG", "kettle", "type:pocsag"),
        ("kettle -blue", "kettle", "blue"),
        ("kettle -bl*", "kettle", "bl*"),
        ("-type:dmr -type:pocsag", "", "type:dmr,pocsag"),
        ("-tag:missing", "", "tag:missing"),
    ],
)
def test_exclusions(client: Any, query: str, positive: str, reject: str) -> None:
    before = places(everything(client, q=positive))
    omit = set(places(everything(client, q=reject)))
    wanted = [item for item in before if item not in omit]
    assert wanted and (not omit or len(wanted) < len(before))
    assert places(everything(client, q=query)) == wanted
    assert total(client, q=query)["count"] == len(wanted)
    frozen = client.post("/api/v1/search/freeze", json={"q": query})
    assert frozen.json()["items"] == len(wanted)


@pytest.mark.parametrize(
    ("pattern", "whole"),
    [
        ("ke?tle", "kettle"),
        ("note:para*", "note:parasol"),
        ("correction:umbr*", "correction:umbrella"),
        ("name:dep*", "name:depot"),
    ],
)
def test_prefix_and_wildcard(client: Any, pattern: str, whole: str) -> None:
    wanted = places(everything(client, q=whole))
    assert wanted
    assert places(everything(client, q=pattern)) == wanted
    assert total(client, q=pattern)["count"] == len(wanted)


def test_prefix_matches_both_spellings(client: Any) -> None:
    # extra() supplies both spellings. Fuzzy matching is not needed.
    kettle = set(places(everything(client, q="kettle")))
    kettel = set(places(everything(client, q="kettel")))
    assert kettle and kettel and kettle.isdisjoint(kettel)
    assert set(places(everything(client, q="Kett*"))) == kettle | kettel


def test_edit_word_plan(client: Any, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    statements = []
    execute = AsyncCursor.execute

    async def capture(cursor, query, params=None, **kwargs):
        text = query.decode() if isinstance(query, bytes) else query
        if isinstance(text, str) and "FROM viewer.edit" in text and "SELECT DISTINCT kind" in text:
            statements.append((text, params))
        return await execute(cursor, query, params, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(AsyncCursor, "execute", capture)
        found = ask(client, q="note:parasol")
    assert found["items"] and statements
    for text, params in statements:
        plan = "\n".join(row[0] for row in world.pg.execute(f"EXPLAIN {text}".encode(), params))
        assert "edit_words" in plan, f"Edit word search missed its word index: {plan}"


def test_geographic_filter(client: Any, world: World) -> None:
    # The invented track moves a hundredth of a degree north and west at each step.
    track = world.pg.execute(
        """SELECT e.event_key,r.uid,ST_X(o.geog::geometry),ST_Y(o.geog::geometry)
           FROM radio.position o JOIN radio.event e ON e.id=o.event_id
           JOIN radio.recording r ON r.id=e.recording_id ORDER BY e.t"""
    ).fetchall()
    assert len(track) == 12
    points = [(key, recording.hex) for key, recording, _, _ in track]
    _, _, east, south = track[0]
    _, _, west, north = track[-1]
    near = f"near:{south},{east},2"
    box = f"bbox:{track[3][2]},{south},{track[1][2]},{north}"
    across_date_line = f"bbox:{east + 170},{south},{west - 170},{north}"
    for query, expected_points in [
        (near, points[:2]),
        (box, points[1:4]),
        (f"{box} {near}", points[1:2]),
        (across_date_line, []),
    ]:
        assert places(everything(client, q=query)) == expected_points[::-1]
        assert total(client, q=query)["count"] == len(expected_points)


def test_filters_in_pairs(client: Any, items: list[Item]) -> None:
    """Every two filters that do not set the same thing, against the same check."""
    wrong, some = [], 0
    for one, two in combinations(CASES, 2):
        (a, fits_a), (b, fits_b) = CASES[one], CASES[two]
        if any(
            a[key] != b[key] and key not in ("words", "tags", "has", "fields")
            for key in a.keys() & b.keys()
        ):
            continue
        given = {**a, **b}
        for key in a.keys() & b.keys() & {"words", "tags", "has", "fields"}:
            given[key] = a[key] + b[key]
        if "roles" in given:
            identities = given["identities"]
            if len(identities) > 1 or identities != CASES["identity with a role"][0]["identities"]:
                continue
        wanted = expected(items, given, fits_a, fits_b)
        some += bool(wanted)
        if places(everything(client, filter=given)) != wanted:
            wrong.append((one, two, "rows"))
        if total(client, filter=given)["count"] != len(wanted):
            wrong.append((one, two, "count"))
    assert wrong == []
    assert some > 150


def test_every_named_field_of_every_type(client: Any) -> None:
    """Each can be asked for. That a value is found is checked above, for each way to keep one."""
    shown_fields = ask(client, "/fields")
    for name in {one for names in shown_fields["types"].values() for one in names}:
        ask(client, filter={"fields": [{"name": name, "value": "nothing"}], "routine": True})


@pytest.mark.parametrize("text", ["150.0125", "150.0125 MHz", "150012500", "freq:150.0125"])
def test_one_frequency_in_four_ways(client: Any, items: list[Item], text: str) -> None:
    found = ask(client, q=text, limit=200)
    wanted = [i for i in items if i.values["freq"] == 150012500 and i.values["kind"] != "frame"]
    assert places(found["items"]) == [(i.key, i.recording.hex) for i in wanted]
    assert [part["says"] for part in found["read"]] == ["Frequency 150.0125 MHz"]
    assert found["filter"] == {"frequencies": [{"hz": 150012500, "tolerance": 0}]}


def test_a_band_leaves_out_its_upper_edge(client: Any) -> None:
    found = lambda text: sorted({row["freq_hz"] for row in everything(client, q=text)})
    assert found("freq:160..160.025") == [160_000_000, 160_012_500]
    assert found("freq:160.0125..160.025") == [160_012_500]
    assert found("freq>=160.0125 freq<=160.025") == [160_012_500, 160_025_000]
    assert found("freq:160.013~500Hz") == [160_012_500]
    assert found("freq:160.013") == []


def test_exact_and_fuzzy(client: Any) -> None:
    texts = lambda **more: sorted(row["text"] or "" for row in everything(client, **more))
    assert texts(q="kettel") == ["a kettel is blue"]
    fuzzy = texts(q="kettel", mode="fuzzy")
    assert "kettle blue" in fuzzy
    assert "a kettel is blue" in fuzzy
    assert texts(q='"blue kettle" receiver:EX-Receiver-3') == []
    assert texts(q="blue kettle receiver:EX-Receiver-3") == ["kettle blue"]
    # A call sign is never fuzzy.
    assert texts(q="EX-10", mode="fuzzy") == texts(q="EX-10")


@pytest.mark.parametrize("name", ["Example-Mixed", "example-mixed", "example-mixed,dmr"])
def test_a_type_with_capitals(client: Any, name: str) -> None:
    found = everything(client, q=f"kettle type:{name}")
    assert [row["text"] for row in found if row["type"] != "dmr"] == ["a kettle in capitals"]


def test_punctuation_is_kept(client: Any) -> None:
    texts = lambda q: sorted(
        row["text"] for row in everything(client, q=f"{q} receiver:EX-Receiver-3")
    )
    assert texts("EX-10") == ["EX-10 calls"]
    assert texts("EX-101") == ["EX-101 calls"]
    assert texts("EX/10") == ["EX/10 calls"]
    assert texts("EX.10") == ["EX.10 calls"]
    assert texts('"1.5"') == ["version 1.5 of it"]
    assert texts('"1-5"') == []


def test_which_field_matched(client: Any) -> None:
    marks = lambda **more: [row["matched"] for row in everything(client, **more)]
    for text, place in {
        "note:parasol": "note",
        "lantern": "said",
        "umbrella": "correction",
        '"bring the" type:pocsag': "text",
        "depot": "name",
        "seen": "tag",
    }.items():
        found = marks(q=text)
        assert found
        assert all(place in row[0]["in"] for row in found), text
    [[first, *_], *_] = marks(q="id:dmr-radio::EX-101")
    assert first["in"] == ["identity"]
    assert first["identities"] == [{"id": "dmr-radio::EX-101", "role": "sender"}]
    fields = {"fields": [{"name": "opcode", "value": 77}], "routine": True}
    assert marks(filter=fields) == [[{"asked": "opcode:77", "in": ["correction"]}]]


def test_the_models_name_is_not_what_was_said(world: World, client: Any) -> None:
    [(text,)] = world.pg.execute(
        "SELECT text FROM radio.document WHERE part='transcript'"
    ).fetchall()
    assert "model-a" in text  # so the loader's own text does have it
    for word in ("model-a", "automatic", "mistakes"):
        assert ask(client, q=word)["items"] == []
    assert len(ask(client, q='said:"ring the lantern"')["items"]) == 1


@pytest.fixture(scope="module")
def early(tmp_path_factory: pytest.TempPathFactory) -> Iterator[World]:
    """A viewer whose worker never ran. It starts without a single recording."""
    if os.getenv("TEST_PARADEDB") != "1":
        pytest.skip("set TEST_PARADEDB=1 with Docker and the search extra")
    folder = tmp_path_factory.mktemp("early")
    folder.chmod(0o700)
    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
        made = made_world(folder, pg, dsn)
        yield made
        for client in made.clients:
            client.__exit__(None, None, None)


ODD: dict[str, dict[str, Any]] = {
    "fuzzy": {"words": [{"text": "kettel"}], "mode": "fuzzy"},
    "fuzzy name": {"words": [{"text": "depto", "place": "name"}], "mode": "fuzzy"},
    "missing type": {"types": ["zeppelin"]},
    "missing tag": {"tags": ["zeppelin"]},
    "missing identity": {"identities": [{"id": "dmr-radio::EX-9999"}]},
    "missing identity and a word": {
        "identities": [{"value": "EX-9999"}],
        "words": [{"text": "kettle"}],
    },
    "missing recording": {"recordings": ["0" * 32]},
    "missing receiver": {"receivers": ["EX-Receiver-9"], "words": [{"text": "kettle"}]},
}


@pytest.mark.parametrize("loaded", [False, True])
def test_every_filter_before_the_worker_ran(early: World, loaded: bool) -> None:
    client = early.browser()
    if loaded:
        for recording in (*data.recordings(), extra()):
            load(early, recording)
    items = every_item(early)
    assert bool(items) == loaded
    # Words are found in the search rows, which the worker makes. All else must be there at once.
    for name, given in {**{name: given for name, (given, _) in CASES.items()}, **ODD}.items():
        rows = everything(client, filter=given)
        assert total(client, filter=given)["count"] == len(rows), name
        total(client, filter=given, routine="")
        ask(client, "/identities", filter=given)
        marker = ask(client, filter=given)["marker"]
        if marker:
            assert ask(client, "/arrivals", filter=given, marker=marker)["count"] == 0, name
        frozen = client.post("/api/v1/search/freeze", json={"filter": given})
        assert frozen.status_code in (200, 201), (name, frozen.text)
        assert frozen.json()["items"] == len(rows), name
        if name in CASES and "words" not in given:
            assert places(rows) == expected(items, given, CASES[name][1]), name
        elif name in ODD:
            assert rows == [], name
    if loaded:
        found = ask(client, q="EX-101")
        assert found["items"] and found["indexing"]
        assert found["items"][0]["matched"][0]["in"] == ["identity"]


def test_an_identity(client: Any) -> None:
    found = ask(client, q="dmr-radio::EX-101")
    assert len(found["items"]) == data.EXPECTED["EX-101 ordinary items"] + 1  # and an edited frame
    hidden = ask(client, "/count", q="dmr-radio::EX-101", routine="")
    assert hidden["count"] == data.EXPECTED["EX-101 routine items"] - 1
    # One number on two systems is two identities, and never EX-10.
    both = ask(client, "/identities", q="EX-101")["identities"]
    assert [one["scheme"] for one in both] == ["dmr-radio", "nxdn-radio"]
    assert both[0]["name"] == "Bus depot"
    uses = {(use["role"], use["kind"]): use["events"] for use in both[0]["uses"]}
    assert uses == {("sender", "call"): 5, ("sender", "message"): 3, ("sender", "frame"): 26}
    # Every role: a talkgroup is a group in calls and frames.
    [group] = ask(client, "/identities", q="id:dmr-group::EX-TG7")["identities"]
    assert {use["kind"] for use in group["uses"]} == {"call", "frame"}


@pytest.mark.parametrize("minutes", [0, 7, 60, 97])
def test_identity_counts_in_a_part_of_an_hour(client: Any, items: list[Item], minutes: int) -> None:
    start = datetime(2025, 10, 25, 23, 41, 3, tzinfo=UTC)
    end = start + timedelta(minutes=minutes, seconds=1)
    given = {
        "identities": [{"id": "dmr-group::EX-TG8"}],
        "from": stamp(start),
        "to": stamp(end),
    }
    [one] = ask(client, "/identities", filter=given)["identities"]
    wanted: dict[tuple[str, str], int] = {}
    for item in items:
        for role, scheme, value in item.who:
            if (scheme, value) == ("dmr-group", "EX-TG8") and start <= item.t < end:
                key = role, item.values["kind"]
                wanted[key] = wanted.get(key, 0) + 1
    assert {(use["role"], use["kind"]): use["events"] for use in one["uses"]} == wanted
    assert ask(client, "/count", filter=given | {"routine": True})["count"] == sum(wanted.values())


def test_checks_are_three(client: Any) -> None:
    pager = lambda check: total(client, q=f"type:pocsag kind:message check:{check}")["count"]
    assert pager("failed") == data.EXPECTED["pager messages that failed"]
    assert pager("passed") + pager("failed") == data.EXPECTED["pager messages"]
    assert pager("none") == 0
    assert total(client, q="check:none")["count"] > 0


def test_a_weak_signal_needs_a_time(client: Any) -> None:
    for text in ("snr>=29", "snr<40", "snr:10..20", "snr<40 to:2025-10-26"):
        error = ask(client, q=text, status=400)["error"]
        assert error["code"] == "need_time"
        assert {"from", "to"} <= error["suggest"].keys()
        ask(client, "/count", q=text, status=400)
        refused = client.post("/api/v1/search/freeze", json={"q": text})
        assert refused.json()["error"]["code"] == "need_time"
    ask(client, q="snr>=30")
    assert ask(client, q="snr>=5 snr<20 from:2025-10-25")["items"]


def test_three_kinds_of_nothing(world: World, client: Any) -> None:
    nothing = ask(client, q="zeppelin")
    assert (nothing["items"], nothing["empty"], nothing["captured"]) == ([], "no_matches", True)
    # The hour in which nothing was recorded.
    away = ask(client, q="from:2025-10-26T02:10Z to:2025-10-26T02:50Z")
    assert (away["items"], away["empty"], away["captured"]) == ([], "no_capture", False)
    there = "from:2025-10-25T22:10Z to:2025-10-25T22:20Z"
    assert ask(client, q=f"{there} receiver:EX-Receiver-3")["empty"] == "no_capture"
    world.pg.execute(
        "UPDATE viewer_derived.loaded SET stamp='old' WHERE step IN ('search','tunings')"
    )
    try:
        for endpoint in ("search", "calls/conversations"):
            params = {"q": "zeppelin from:2025-10-31T18:00Z to:2025-11-01T08:00Z"}
            page = client.get(f"/api/v1/{endpoint}", params=params).json()
            assert page["loading"] and not page["captured"]
            assert page["empty"] == "no_capture"
            assert page["last_recorded"] == "2025-10-27T12:00:00.000000Z"
        assert ask(client, q="tag:nonexistent")["empty"] == "no_matches"
        assert ask(client, q="zeppelin")["empty"] == "indexing"
        assert ask(client, "/count", q="kettle")["state"] == "stale"
        found = ask(client, q="kettle")
        assert (found["indexing"], found["empty"]) == (True, None)
    finally:
        catch_up(world)


def test_unknown_names_are_noted(client: Any) -> None:
    for text, said in {
        "type:dmr,tetrra": "no type called tetrra",
        "tag:missing": "no tag called missing",
        "id:EX-9999": "no identity EX-9999",
    }.items():
        assert any(said in note for note in ask(client, q=text)["notes"]), text


def test_a_number_can_be_an_identity_too(world: World, client: Any) -> None:
    world.pg.execute("INSERT INTO radio.party(scheme,value) VALUES('example-pager','150012500')")
    try:
        assert ask(client, q="150012500")["also_identities"] == ["example-pager::150012500"]
        assert ask(client, q="150.0125")["also_identities"] == []
    finally:
        world.pg.execute("DELETE FROM radio.party WHERE scheme='example-pager'")


def test_refused(client: Any) -> None:
    refused: list[tuple[dict[str, Any], str]] = [
        ({"q": 'blue "kettle'}, "bad_query"),
        ({"filter": "{"}, "bad_filter"),
        ({"filter": '{"wrods":[]}'}, "bad_filter"),
        ({"q": "type:dmr", "filter": {"types": ["pocsag"]}}, "set_twice"),
        ({"mode": "roughly"}, "bad_filter"),
        ({"zone": "Nowhere"}, "bad_zone"),
        ({"limit": "0"}, "bad_number"),
    ]
    for params, code in refused:
        assert ask(client, status=400, **params)["error"]["code"] == code
    for path in ("", "/count"):
        assert ask(client, path, status=410, after="abc")["error"]["code"] == "list_expired"
    for path in ("/arrivals", "/count"):
        assert ask(client, path, status=410, marker="abc")["error"]["code"] == "list_expired"
    for body in ({"query": "kettle"}, {"q": 5}, {"filter": {"words": 1}}, {"marker": 5}):
        assert client.post("/api/v1/search/freeze", json=body).status_code == 400


def test_a_frozen_list_stays(world: World, client: Any, items: list[Item]) -> None:
    page = ask(client, q="kettle", limit=5)
    late = data.Recording("very-late", "EX-Receiver-3", NOON - HOUR, EDGE)
    late.heard("example", 5, decoded={"text": "one more kettle"})
    wanted = expected(items, *CASES["word"])
    freeze = lambda **more: client.post(
        "/api/v1/search/freeze", json={"q": "kettle", **more}
    ).json()
    load(world, late)
    try:
        catch_up(world)
        assert freeze()["items"] == len(wanted) + 1
        frozen = freeze(marker=page["marker"])
        assert frozen["items"] == len(wanted)
        assert ask(client, "/arrivals", q="kettle", marker=page["marker"])["count"] == 1
    finally:
        remove(world, late.name)
        catch_up(world)
    kept = world.pg.execute(
        "SELECT key,recording FROM viewer.selection_item WHERE selection=%s ORDER BY place",
        (frozen["selection"],),
    ).fetchall()
    assert [(key, uid.hex) for key, uid in kept] == wanted


def test_a_very_small_number(world: World, client: Any, items: list[Item]) -> None:
    """Python writes 0.00001 as 1e-05, and each way of writing it must find the same item."""
    change(client, "correction", 0.00001, items=[{"key": items[0].key}], subject="opcode")
    for value in (0.00001, "0.00001", "1e-05", "1E-5"):
        given = {"fields": [{"name": "opcode", "value": value}], "routine": True}
        assert [row["key"] for row in everything(client, filter=given)] == [items[0].key], value
        assert total(client, filter=given)["count"] == 1, value
