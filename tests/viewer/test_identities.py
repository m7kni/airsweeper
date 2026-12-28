"""The page of one identity against a plain count of every item. All rows are invented."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from airsweeper.listen.nxdn import _fields
from airsweeper.viewer.refresh import identities as step
from tests.viewer import data
from tests.viewer.test_edits import World, change, world
from tests.viewer.test_refresh import catch_up, faint, frames_for_many, load, remove

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]

RADIO = "dmr-radio::EX-101"
SPAN: dict[str, Any] = {
    "from": "2025-10-26T00:20:00Z",
    "to": "2025-10-26T05:10:30Z",
}  # parts of two hours


def every_sort() -> data.Recording:
    """One radio in every sort of item, in words that the decoders use."""
    made = data.Recording(
        "sorts", "EX-Receiver-3", datetime(2025, 10, 26, 4, 30, tzinfo=UTC), data.TRUNKED
    )
    radio = {"scheme": "dmr-radio", "value": "EX-160"}
    other = {"scheme": "dmr-radio", "value": "EX-161"}
    says: list[tuple[str, dict[str, Any]]] = [
        ("status", {"type": "status"}),
        ("status", {"type": "CSBK", "service": "status", "status": 4}),
        ("control", {"type": "CSBK", "service": "site status"}),
        ("control", {"type": "CSBK", "registration_required": True}),
        ("registration", {"type": "CSBK", "service": "registration request"}),
        ("registration", {"type": "packet header", "action": "user deregistration"}),
        (
            "registration",
            {"type": "packet header", "application": "ARS", "action": "presence query"},
        ),
        ("control", {"type": "CSBK", "service": "years"}),  # not ARS
        ("text", {"type": "text", "text": "hello from EX"}),
    ]
    for i, (_, decoded) in enumerate(says):
        made.heard("example", 10 + i, decoded=decoded, parties=[{**radio, "role": "sender"}])
    place: dict[str, Any] = {"latitude": 0.1, "longitude": 0.1}
    for i, text in enumerate(({}, {"text": "here"})):
        decoded = {"type": "fix", **text}
        made.add("positions", "example", 60 + i, passed=True, check="example", decoded=decoded,
            parties=[{**radio, "role": "sender"}], **place)  # fmt: skip
    level = {"name": "voltage", "value": 7, "unit": "V", "party": radio}
    made.heard("example", 70, decoded={"type": "reading"},
        parties=[{**radio, "role": "device"}], measurements=[level])  # fmt: skip
    both = [
        {**radio, "role": "sender"},
        {**radio, "role": "receiver"},
        {**other, "role": "receiver"},
    ]
    made.heard("example", 80, decoded={"type": "state"}, parties=both)  # one item, two roles
    made.add("calls", "example", 90, seconds=2, status="ok", parties=both[1:])
    # On the very edges of the span below: the start counts and the end does not.
    made.heard("example", 2430, decoded={"type": "state"}, parties=both[:1])
    return made


WANTED = {
    ("message", "text"): 1, ("message", "text with position"): 1, ("frame", "position"): 1,
    ("frame", "registration"): 3, ("frame", "status"): 2, ("frame", "reading"): 1,
    ("frame", "control"): 5, ("call", "call"): 1,
}  # fmt: skip


@pytest.fixture
def full(world: World) -> Iterator[World]:
    for recording in (*data.recordings(), faint(), frames_for_many(), every_sort()):
        load(world, recording)
    catch_up(world)
    yield world


def ask(client: Any, path: str = "/one", status: int = 200, **params: Any) -> Any:
    reply = client.get("/api/v1/identities" + path, params=params)
    assert reply.status_code == status, reply.text
    return reply.json()


def everybody(world: World) -> list[str]:
    rows = world.pg.execute("SELECT scheme,value FROM radio.party ORDER BY 1,2")
    return [f"{scheme.replace('/', '%2F')}::{value.replace('/', '%2F')}" for scheme, value in rows]


def items(world: World) -> dict[int, tuple[datetime, str, defaultdict[str, set[str]]]]:
    """Every item with its time, its kind and the roles of all that it names."""
    found = {n: (t, kind, defaultdict(set)) for n, t, kind in world.pg.execute(
        "SELECT id,t,kind::text FROM radio.event")}  # fmt: skip
    for number, role, scheme, value in world.pg.execute(
        "SELECT event_id,role,scheme,value FROM radio.event_party JOIN radio.party ON id=party_id"
    ):
        found[number][2][f"{scheme}::{value}"].add(role)
    return found


def text(t: datetime) -> str:
    return t.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def plain(world: World, who: str, start: str = "", end: str = "") -> dict[str, Any]:
    """What the page must say, counted here from every single item."""
    edges = [datetime.fromisoformat(one) if one else None for one in (start, end)]
    times, kinds, roles, by_kind, met = [], Counter(), Counter(), Counter(), defaultdict(list)
    for t, kind, named in items(world).values():
        if who not in named or (edges[0] and t < edges[0]) or (edges[1] and t >= edges[1]):
            continue
        times.append(t)
        kinds[kind] += 1
        for role in named[who]:
            roles[role] += 1
            by_kind[kind, role] += 1
        for other in named.keys() - {who}:
            met[other].append((t, kind))
    return {
        "events": len(times),
        "first": text(min(times)) if times else None,
        "last": text(max(times)) if times else None,
        "roles": dict(roles),
        "kinds": {kind: (n, {r: m for (k, r), m in by_kind.items() if k == kind}) for kind, n in kinds.items()},
        "met": {
            other: (len(all_), text(min(all_)[0]), text(max(all_)[0]), dict(Counter(k for _, k in all_)))
            for other, all_ in met.items()
        },
    }  # fmt: skip


def said(found: dict[str, Any]) -> dict[str, Any]:
    for one in found["kinds"]:  # the parts of a kind add up to it
        assert sum(part["events"] for part in one["parts"]) == one["events"]
        assert min(part["first"] for part in one["parts"]) == one["first"]
    assert found["met_count"] == len(found["met"])
    return {
        **{name: found[name] for name in ("events", "first", "last", "roles")},
        "kinds": {one["kind"]: (one["events"], one["roles"]) for one in found["kinds"]},
        "met": {
            one["id"]: (one["events"], one["first"], one["last"], one["kinds"])
            for one in found["met"]
        },
    }


def test_every_number_of_every_identity(full: World) -> None:
    client = full.browser()
    who = everybody(full)
    assert len(who) > 50
    for one in who:
        found = ask(client, id=one, most=1000)
        assert (found["state"], found["loading"]) == ("exact", False)
        assert said(found) == plain(full, one), one
    for one in ("dmr-radio::EX-160", "dmr-group::EX-TG8", "dmr-radio::EX-1", RADIO):
        found = ask(client, id=one, most=1000, **SPAN)
        assert said(found) == plain(full, one, SPAN["from"], SPAN["to"]), one
    # The span really leaves something out: the item on its end.
    every = ask(client, id="dmr-radio::EX-160")["events"]
    assert ask(client, id="dmr-radio::EX-160", **SPAN)["events"] == every - 1


def test_the_radio_with_eight_ordinary_and_26_routine_items(full: World) -> None:
    client = full.browser()
    found = ask(client, id=RADIO)
    ordinary, routine = (
        data.EXPECTED["EX-101 ordinary items"],
        data.EXPECTED["EX-101 routine items"],
    )
    assert (found["events"], found["routine"]) == (ordinary + routine, routine) == (34, 26)
    parts = {part["what"]: part["events"] for one in found["kinds"] for part in one["parts"]}
    assert parts == {"call": 5, "text": 3, "registration": 26}
    [group] = found["met"]
    assert (group["id"], group["events"]) == ("dmr-group::EX-TG8", 34)
    # The same number on another system is another identity.
    assert [one["id"] for one in found["same_number"]] == ["nxdn-radio::EX-101"]
    other = ask(client, id="nxdn-radio::EX-101")
    assert (other["events"], [one["id"] for one in other["met"]]) == (1, ["nxdn-group::EX-TG7"])
    assert found["identity"]["network"] is None


def test_the_sorts_of_items(full: World) -> None:
    client = full.browser()
    found = ask(client, id="dmr-radio::EX-160")
    parts = {(k["kind"], p["what"]): p["events"] for k in found["kinds"] for p in k["parts"]}
    assert parts == WANTED
    # An item that names it in two roles is one item.
    assert sum(found["roles"].values()) == found["events"] + 1
    edge: dict[str, Any] = {"from": "2025-10-26T05:10:30Z", "to": "2025-10-26T05:10:31Z"}
    assert ask(client, id="dmr-radio::EX-160", **edge)["events"] == 1
    assert ask(client, id="dmr-radio::EX-160", to=edge["from"])["events"] == found["events"] - 1


@pytest.mark.parametrize("worker", [False, True], ids=["counted directly", "read by the worker"])
def test_the_words_of_each_decoder(world: World, worker: bool) -> None:
    """The numbers are the same from the items and from the hourly tables."""
    rate = {"measurements": [{"name": "symbol_rate", "value": 4800, "unit": "Bd"}]}
    nxdn = [_fields(bytes([code, 0, 0, 0, 1, 0, 2, 0, 0, 0])) for code in (0x30, 0x31, 0x32, 0x33)]
    nxdn += [_fields(bytes([1, 0, 0, 0, 1, 0, 2, 0, 0, 0]))]  # a voice call
    assert [one and one["type"] for one in nxdn] == [
        "status-inquiry", "status-answer", "status", "status-response", "voice-call",
    ]  # fmt: skip
    says: list[tuple[str, dict[str, Any]]] = [
        *(("nxdn-data", {**(one or {}), **rate}) for one in nxdn),
        ("tetra", {"type": "broadcast-status", "status": 1}),
        ("dmr-data", {"type": "status or precoded", "status": 1}),
        ("dmr-data", {"type": "response", "status": 1}),  # whether a packet arrived
        ("dmr-data", {"type": "CSBK", "service": "site status", **rate}),
        ("dmr-data", {"type": "short link control", "service": "repeater status"}),
        ("lorawan", {"type": "PHY frame", "message_type": "join-request"}),
        ("lorawan", {"type": "PHY frame", "message_type": "rejoin-request"}),
        ("nxdn-data", {"type": "scch", "message": "registration", **rate}),
    ]
    made = data.Recording(
        "words", "EX-Receiver-3", datetime(2025, 10, 26, 4, 30, tzinfo=UTC), data.TRUNKED
    )
    radio = [{"scheme": "nxdn-radio", "value": "EX-170", "role": "sender"}]
    for i, (mode, decoded) in enumerate(says):
        made.heard(mode, 10 + i, decoded={**decoded, "parties": radio})
    load(world, made)
    if worker:
        catch_up(world)
    found = ask(world.browser(), id="nxdn-radio::EX-170")
    assert (found["state"], found["loading"]) == ("exact", not worker)
    [frames] = found["kinds"]
    parts = {part["what"]: part["events"] for part in frames["parts"]}
    assert parts == {"status": 6, "registration": 3, "reading": 2, "control": 2}


def test_the_same_numbers_as_the_search(full: World) -> None:
    client = full.browser()
    [(key, uid)] = full.pg.execute(
        """SELECT e.event_key,r.uid FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
        JOIN radio.event_party x ON x.event_id=e.id JOIN radio.party p ON p.id=x.party_id
        WHERE p.scheme='dmr-radio' AND p.value='EX-101' AND e.kind='frame' ORDER BY e.t LIMIT 1"""
    )
    change(client, "tag", True, items=[{"key": key, "recording": uid.hex}], tag="odd")
    t = sorted(t for t, _, named in items(full).values() if RADIO in named)
    part: dict[str, Any] = {"from": text(t[3]), "to": text(t[-5])}
    for times in (part, {}):
        given = {"q": "", "filter": json.dumps({"identities": [{"id": RADIO}], **times})}
        page = client.get("/api/v1/search", params=given).json()
        count = [
            client.get("/api/v1/search/count", params={**given, "marker": page["marker"], **more})
            for more in ({}, {"routine": 1})
        ]
        shown, hidden = [one.json()["count"] for one in count]
        found = ask(client, id=RADIO, marker=page["marker"], **times)
        assert (found["events"], found["routine"]) == (shown + hidden, hidden)
        assert found["marker"] == page["marker"]
        assert shown and hidden
    assert (shown, hidden) == (9, 25)  # an edited frame is an ordinary item


def test_numbers_before_the_worker_and_up_to_the_marker(full: World) -> None:
    client = full.browser()
    trunk, overlap = data.recordings()[1:3]
    one = "dmr-group::EX-TG7"
    before = ask(client, id=one, most=1000)
    # The worker has not read this load. What it had read is not used, and nothing is lost.
    late = data.Recording("late-two", "EX-Receiver-1", datetime(2025, 10, 26, 7, tzinfo=UTC), data.TRUNKED,
        rows=[])  # fmt: skip
    late.add("calls", "dmr", 5, source="EX-199", talkgroup="EX-TG7", seconds=3, status="ok")
    load(full, late)
    now = ask(client, id=one, most=1000)
    assert (now["state"], now["loading"], now["events"]) == ("exact", True, before["events"] + 1)
    assert said(now) == plain(full, one)
    listed = ask(client, id=one, most=1000, marker=before["marker"])
    assert said(listed) == said(before)
    catch_up(full)
    assert said(ask(client, id=one, most=1000, marker=before["marker"])) == said(before)
    # A recording that is loaded again with fewer items, and one that has gone.
    half = data.Recording(
        trunk.name, trunk.receiver, trunk.start, trunk.centre, rows=trunk.rows[::2]
    )
    load(full, half, "2")
    remove(full, overlap.name)
    changed = plain(full, one)
    assert 0 < changed["events"] < before["events"]
    assert said(ask(client, id=one, most=1000)) == changed
    catch_up(full)
    assert said(ask(client, id=one, most=1000)) == changed
    gone = ask(client, id=RADIO)
    assert (gone["events"], gone["first"], gone["kinds"], gone["met"]) == (0, None, [], [])


def test_numbers_that_cannot_be_exact_say_so(full: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from airsweeper.viewer.api import identities

    client = full.browser()
    before = ask(client, id="dmr-group::EX-TG7")
    load(full, data.Recording("quiet", "EX-Receiver-1", datetime(2025, 10, 26, 8, tzinfo=UTC),
        data.TRUNKED, rows=data.recordings()[1].rows[:1]))  # fmt: skip
    # Reading the new recording takes longer than there is time for.
    monkeypatch.setattr(identities, "WHAT", f"(pg_sleep(9)::text||{step.WHAT})")
    monkeypatch.setattr(identities, "_NEW_SECONDS", 0.2)
    found = ask(client, id="dmr-group::EX-TG7")
    assert (found["state"], found["loading"], found["events"]) == ("stale", True, before["events"])


def test_names_and_equal_numbers(full: World) -> None:
    client = full.browser()
    assert ask(client, "")["identities"] == []
    change(client, "name", "Gate two", subject="nxdn-radio::EX-101")
    change(client, "name", "Bus depot", subject=RADIO)
    change(client, "name", "Never heard", subject="dmr-radio::EX-999")
    full.pg.execute("INSERT INTO viewer.edit VALUES('name','no identity','owner',NULL,'\"x\"')")
    found = ask(client, "")
    assert [(one["name"], one["id"], one["events"]) for one in found["identities"]] == [
        ("Bus depot", RADIO, 34), ("Gate two", "nxdn-radio::EX-101", 1),
        ("Never heard", "dmr-radio::EX-999", 0),
    ]  # fmt: skip
    two = ask(client, "", value="ex-101")["identities"]
    assert [(one["id"], one["events"]) for one in two] == [(RADIO, 34), ("nxdn-radio::EX-101", 1)]
    assert ask(client, "", value="EX-10")["identities"][0]["value"] == "EX-10"
    page = ask(client, id="dmr-group::EX-TG8")
    assert "Bus depot" in [one["name"] for one in page["met"]]
    assert ask(client, id=RADIO)["identity"]["name"] == "Bus depot"


def test_the_identities_of_an_item(full: World) -> None:
    client = full.browser()
    rows = full.pg.execute(
        """SELECT e.event_key,r.uid FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
        JOIN radio.event_party x ON x.event_id=e.id JOIN radio.party p ON p.id=x.party_id
        WHERE p.scheme='dmr-radio' AND p.value='EX-101' ORDER BY e.t LIMIT 1"""
    )
    [(key, uid)] = rows
    for params in ({}, {"recording": uid.hex}):
        found = ask(client, f"/item/{key}", **params)
        assert [(one["id"], one["roles"]) for one in found["identities"]] == [
            ("dmr-group::EX-TG8", ["group"]), (RADIO, ["sender"]),
        ]  # fmt: skip
        assert found["identities"][1]["events"] == 34
        for one in found["identities"]:
            assert (
                one["events"]
                == ask(client, id=one["id"])["events"]
                == plain(full, one["id"])["events"]
            )
    # A better decoder gives it another key. The link from before still works.
    change(client, "favourite", True, items=[{"key": key, "recording": uid.hex}])
    new = key[::-1]
    full.pg.execute(
        "UPDATE radio.event SET event_key_bytes=decode(%s,'hex'),uid=left(%s,32)::uuid WHERE event_key=%s",
        (new, new, key),
    )
    ask(client, f"/item/{key}", status=404)
    full.pg.execute(
        """WITH one AS (UPDATE viewer.item SET key=%s WHERE key=%s RETURNING id), made AS (
            INSERT INTO viewer.change_set(source,edit) VALUES('worker','{}') RETURNING seq)
        INSERT INTO viewer.change(change_set,kind,subject,source,item,before,result)
        SELECT seq,'link','','worker',id,jsonb_build_object('key',%s::text,'recording',%s::text),'done'
        FROM one,made""",
        (new, key, key, str(uid)),
    )
    assert ask(client, f"/item/{key}")["identities"][1]["id"] == RADIO
    ask(client, "/item/abc", status=400)
    ask(client, "/item/" + "0" * 64, status=404)


def test_wrong_requests(full: World) -> None:
    client = full.browser()
    for params in (
        {}, {"id": "EX-101"}, {"id": "dmr-radio:net:EX-101"}, {"id": RADIO, "from": "yesterday"},
        {"id": RADIO, "from": SPAN["to"], "to": SPAN["from"]}, {"id": RADIO, "most": "x"},
        {"id": "a::b%00"},
    ):  # fmt: skip
        ask(client, status=400, **params)
    assert ask(client, status=410, id=RADIO, marker="abc")["error"]["code"] == "list_expired"
