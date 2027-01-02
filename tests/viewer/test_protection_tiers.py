"""Protection tiers in the viewer: default-key meters, clear outer headers, badges and filters.

Every row here is invented and goes through the real store, importer and viewer HTTP API.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from starlette.testclient import TestClient

from airsweeper import listen_conversations
from airsweeper.viewer.query import parse
from tests.viewer import data
from tests.viewer.data import trunked
from tests.viewer.test_edits import World, world
from tests.viewer.test_refresh import catch_up, load

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]

TIERS = ("clear", "default_key", "obfuscated", "scrambled", "access_restricted", "encrypted")
START = datetime(2025, 1, 1, 10, tzinfo=UTC)


def ask(client: TestClient, endpoint: str, **params: Any) -> Any:
    reply = client.get(f"/api/v1/{endpoint}", params=params)
    assert reply.status_code == 200, reply.text
    return reply.json()


def places(world: World, recording: data.Recording) -> dict[int, dict[str, str]]:
    uid = recording.source["uid"][:32]
    rows = world.pg.execute(
        """SELECT extract(epoch FROM e.t-start)::int,e.event_key,r.uid
        FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
        WHERE r.uid=%s ORDER BY e.t,e.uid""",
        (uid,),
    ).fetchall()
    return {second: {"key": key, "recording": rec.hex} for second, key, rec in rows}


def flatten(parts: list[dict[str, Any]]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for part in parts:
        if "parts" in part:
            found[part["name"]] = flatten(part["parts"])
        else:
            found[part["name"]] = part.get("value", "hidden")
    return found


def test_ac1_default_key_wmbus_meter_is_open_and_measured(world: World) -> None:
    made = data.Recording("protection-default-key", "EX-Receiver", START, data.SENSOR)
    device = {"scheme": "wmbus", "value": "EX-Default-Meter", "role": "device"}
    made.heard(
        "wmbus",
        10,
        decoded={
            "type": "link and transport header only",
            "security_mode": 5,
            "key_source": "default",
            "protection": "default_key",
            "protected": True,
            "complete": True,
            "certainty": "decoded",
        },
        parties=[device],
        measurements=[{"name": "energy", "unit": "Wh", "value": 42, "party": device}],
    )
    default_meta = {"scheme": "wmbus", "value": "EX-Default-Meta", "role": "device"}
    made.heard(
        "wmbus",
        15,
        decoded={
            "type": "link and transport header only",
            "security_mode": 5,
            "protection": "default_key",
            "protected": True,
            "complete": True,
        },
        parties=[default_meta],
        measurements=[{"name": "energy", "unit": "Wh", "value": 43, "party": default_meta}],
    )
    sealed = {"scheme": "wmbus", "value": "EX-Sealed-Meter", "role": "device"}
    made.heard(
        "wmbus",
        20,
        decoded={
            "type": "link and transport header only",
            "security_mode": 3,
            "complete": True,
        },
        parties=[sealed],
    )
    load(world, made)
    catch_up(world)
    client = world.browser()
    by_second = places(world, made)
    place = by_second[10]

    packets = ask(client, "packets", type="wmbus")["items"]
    by_key = {row["key"]: row for row in packets}
    default_places = (place, by_second[15])
    for one in default_places:
        assert by_key[one["key"]]["encrypted"] is False, (
            "default-key wM-Bus frame is hidden as encrypted"
        )
    for one in default_places:
        assert by_key[one["key"]].get("protection") == "default_key"
    assert by_key[place["key"]].get("key_source") == "default"
    assert ask(client, "packets", type="wmbus", protection="encrypted")["items"] == [
        row for row in packets if row["key"] == by_second[20]["key"]
    ]
    assert {
        row["key"]
        for row in ask(client, "packets", type="wmbus", protection="default_key")["items"]
    } == {one["key"] for one in default_places}

    for one, value in ((place, 42), (by_second[15], 43)):
        item = ask(client, f"items/{one['key']}", recording=one["recording"])
        assert (item.get("protection"), item["encrypted"]) == ("default_key", False)
        assert flatten(item["readings"]) == {"energy": value}
        assert item.get("reason") is None

    for device, value in (("wmbus::EX-Default-Meter", 42), ("wmbus::EX-Default-Meta", 43)):
        found = ask(client, "devices", tab="meters", device=device)
        [meter] = found["devices"]
        assert meter["last_heard"].get("protection") == "default_key"
        assert (meter["last_measured"]["value"], meter["last_measured"]["reading_state"]) == (
            value,
            "measured",
        )
        assert meter["last_measured"].get("protection") == "default_key"
        assert [row["reading_state"] for row in found["recent"]] == ["measured"]
        assert {row.get("protection") for row in found["recent"]} == {"default_key"}

    sealed_found = ask(client, "devices", tab="meters", device="wmbus::EX-Sealed-Meter")
    [sealed_meter] = sealed_found["devices"]
    assert sealed_meter["last_heard"].get("protection") == "encrypted"
    assert [row["reading_state"] for row in sealed_found["recent"]] == ["encrypted"]
    assert {row.get("protection") for row in sealed_found["recent"]} == {"encrypted"}
    sealed_item = ask(
        client,
        f"items/{by_second[20]['key']}",
        recording=by_second[20]["recording"],
    )
    assert (sealed_item["encrypted"], sealed_item["protection"]) == (True, "encrypted")


def test_ac2_header_only_encrypted_item_keeps_clear_outer_headers(world: World) -> None:
    made = data.Recording("protection-header-only", "EX-Receiver", START, data.SENSOR)
    made.heard(
        "zwave",
        10,
        decoded={
            "type": "application command",
            "home": "01020304",
            "source": 7,
            "destination": 8,
            "routed": True,
            "command_class": 37,
            "command": 1,
            "message_name": "Binary Switch Set",
            "header_only": True,
            "body_encrypted": True,
            "protected": True,
            "encrypted": True,
            "body_hex": "deadbeef",
        },
    )
    load(world, made)
    catch_up(world)
    client = world.browser()
    place = places(world, made)[10]
    item = ask(client, f"items/{place['key']}", recording=place["recording"])

    assert (item.get("protection"), item["encrypted"], item.get("header_only")) == (
        "encrypted",
        True,
        True,
    )
    assert item["raw"] is None
    assert item["texts"] == []
    fields = flatten(item["fields"])
    assert {
        name: fields.get(name)
        for name in (
            "command_class",
            "command",
            "message_name",
            "home",
            "routed",
            "header_only",
            "body_encrypted",
        )
    } == {
        "command_class": 37,
        "command": 1,
        "message_name": "Binary Switch Set",
        "home": "01020304",
        "routed": True,
        "header_only": True,
        "body_encrypted": True,
    }
    assert "deadbeef" not in str(item)


def test_ac3_every_protection_tier_is_projected_and_filterable(world: World) -> None:
    made = data.Recording("protection-tiers", "EX-Receiver", START, data.SENSOR)
    specs = (
        ("clear", {"type": "PHY frame", "marker": "clear"}),
        ("default_key", {"type": "PHY frame", "marker": "default_key", "key_source": "default"}),
        ("obfuscated", {"type": "PHY frame", "marker": "obfuscated", "protection": "obfuscated"}),
        ("scrambled", {"type": "PHY frame", "marker": "scrambled", "protection": "scrambled"}),
        (
            "access_restricted",
            {"type": "PHY frame", "marker": "access_restricted", "access_restricted": True},
        ),
        (
            "encrypted",
            {
                "type": "PHY frame",
                "marker": "encrypted",
                "protected": True,
                "encrypted": True,
                "header_only": True,
                "source": 1,
            },
        ),
    )
    for index, (_, decoded) in enumerate(specs):
        made.heard("lora", 10 + index, decoded=decoded)
    load(world, made)
    catch_up(world)
    client = world.browser()
    by_second = places(world, made)
    by_tier = {tier: by_second[10 + index] for index, (tier, _) in enumerate(specs)}

    search = ask(client, "search", q="type:lora routine:yes", limit="50")["items"]
    found = {row["key"]: row for row in search}
    assert {tier: found[by_tier[tier]["key"]].get("protection") for tier in TIERS} == {
        tier: tier for tier in TIERS
    }
    assert found[by_tier["encrypted"]["key"]]["header_only"] is True
    assert found[by_tier["clear"]["key"]]["header_only"] is False
    assert found[by_tier["default_key"]["key"]].get("key_source") == "default"

    for tier in TIERS:
        assert {
            row["key"]
            for row in ask(
                client, "search", q=f"type:lora routine:yes protection:{tier}", limit="50"
            )["items"]
        } == {by_tier[tier]["key"]}
    assert {
        row["key"]
        for row in ask(
            client, "search", q="type:lora routine:yes -protection:encrypted", limit="50"
        )["items"]
    } == {by_tier[tier]["key"] for tier in TIERS if tier != "encrypted"}
    assert parse("protection:access_restricted")[0].json()["protections"] == ["access_restricted"]
    assert parse("-protection:encrypted")[0].json()["exclude_protections"] == ["encrypted"]
    assert set(ask(client, "search/fields")["enums"]["protection"]) == set(TIERS)

    packets = ask(client, "packets", type="lora")["items"]
    assert {row["key"]: row.get("protection") for row in packets} == {
        by_tier[tier]["key"]: tier for tier in TIERS
    }
    for tier in TIERS:
        assert {
            row["key"] for row in ask(client, "packets", type="lora", protection=tier)["items"]
        } == {by_tier[tier]["key"]}

    previews = ask(
        client,
        "messages",
        filter=json.dumps({"message_group": "reports", "types": ["lora"]}),
    )["items"]
    assert {row["key"]: row.get("protection") for row in previews} == {
        by_tier[tier]["key"]: tier for tier in TIERS
    }

    for tier in TIERS:
        item = ask(
            client,
            f"items/{by_tier[tier]['key']}",
            recording=by_tier[tier]["recording"],
        )
        assert item.get("protection") == tier
        assert (item["encrypted"], item.get("header_only")) == (
            tier == "encrypted",
            tier == "encrypted",
        )


def test_ac3_trunked_items_and_conversations_project_protection(world: World) -> None:
    made = trunked.recording("protection-trunked")
    made.heard(
        "dmr",
        1,
        decoded={
            "type": "CSBK",
            "protection": "obfuscated",
            "key_source": "default",
            "protected": True,
        },
    )
    made.heard(
        "dmr",
        2,
        decoded={
            "type": "CSBK",
            "protected": True,
            "encrypted": True,
            "algorithm": "RC4",
            "key_id": 1,
        },
    )
    trunked.install(world.pg, world.folder, made, replica=True)
    catch_up(world)
    client = world.browser()
    items = client.get(
        "/api/v1/trunked/items",
        params={
            "view": "frames",
            "from": trunked.START.isoformat(),
            "to": trunked.END.isoformat(),
        },
    )
    assert items.status_code == 200, items.text
    rows = items.json()["items"]
    assert [row.get("protection") for row in rows] == ["encrypted", "default_key"]
    assert [row.get("header_only") for row in rows] == [True, False]

    call = data.Recording("protection-calls", "EX-Receiver", START, data.TRUNKED)
    call.add(
        "calls", "dmr", 10, seconds=4, status="ok", source="EX-A", talkgroup="EX-G", group=True
    )
    call.add(
        "calls",
        "dmr",
        20,
        seconds=4,
        status="encrypted-skip",
        encrypted="yes",
        source="EX-B",
        talkgroup="EX-H",
        group=True,
    )
    load(world, call)
    catch_up(world)
    with world.pg.transaction():
        world.pg.execute("SET LOCAL search_path=radio,public")
        listen_conversations.rebuild(world.pg, replica=True)
    cards = ask(client, "calls/conversations")
    assert cards["items"]
    by_encrypted = {card["encrypted"]: card for card in cards["items"]}
    assert by_encrypted[True]["protection"] == "encrypted"
    assert by_encrypted[False]["protection"] == "clear"
    detail = ask(
        client,
        f"items/{by_encrypted[True]['key']}/conversation",
        recording=by_encrypted[True]["recording"],
    )
    for one in detail["calls"]:
        assert one.get("protection") in TIERS
        assert (one["protection"] == "encrypted") == one["encrypted"]


def test_ac3_call_status_only_encryption_is_protected_everywhere(world: World) -> None:
    made = data.Recording("protection-call-status", "EX-Receiver", START, data.TRUNKED)
    made.add(
        "calls", "dmr", 10, seconds=4, status="ok", source="EX-A", talkgroup="EX-G", group=True
    )
    load(world, made)
    catch_up(world)
    place = places(world, made)[10]
    world.pg.execute("SET search_path=radio,public")
    world.pg.execute(
        "UPDATE call SET status='encrypted-skip' WHERE event_id="
        "(SELECT id FROM event WHERE event_key=%s)",
        (place["key"],),
    )
    assert world.pg.execute(
        "SELECT encrypted FROM event WHERE event_key=%s", (place["key"],)
    ).fetchone() == (False,)
    catch_up(world)
    client = world.browser()
    q = "kind:call type:dmr"
    [row] = [
        one for one in ask(client, "search", q=q, limit="50")["items"] if one["key"] == place["key"]
    ]
    assert (row["encrypted"], row["protection"]) == (True, "encrypted")
    assert {
        one["key"]
        for one in ask(client, "search", q=f"{q} protection:encrypted", limit="50")["items"]
    } == {place["key"]}
    assert ask(client, "search", q=f"{q} protection:clear", limit="50")["items"] == []
    assert ask(client, "search", q=f"{q} -protection:encrypted", limit="50")["items"] == []
    item = ask(client, f"items/{place['key']}", recording=place["recording"])
    assert (item["encrypted"], item["protection"]) == (True, "encrypted")
    assert row["header_only"] is item["header_only"]


def test_ras_does_not_mask_independent_protection(world: World) -> None:
    made = data.Recording("protection-ras", "EX-Receiver", START, data.TRUNKED)
    made.add(
        "calls", "dmr", 10, seconds=4, status="ok", slot=1, code="CC 1",
        source="EX-A", talkgroup="EX-G", group=True,
        protected=True, access_restricted=True,
    )  # fmt: skip
    made.add(
        "calls", "dmr", 20, seconds=4, status="ok", slot=1, code="CC 1",
        source="EX-B", talkgroup="EX-H", group=True, access_restricted=True,
    )  # fmt: skip
    made.add(
        "calls", "dmr", 30, seconds=4, status="ok", slot=1, code="CC 1",
        source="EX-C", talkgroup="EX-I", group=True,
        protected=True, key_source="default", protection="default_key",
    )  # fmt: skip
    load(world, made)
    catch_up(world)
    client = world.browser()
    by_second = places(world, made)
    query = "kind:call type:dmr"
    rows = {row["key"]: row for row in ask(client, "search", q=query, limit="50")["items"]}

    protected_place = by_second[10]
    protected_row = rows[protected_place["key"]]
    assert (
        protected_row["encrypted"],
        protected_row["protection"],
        protected_row["header_only"],
    ) == (True, "encrypted", True)
    protected_item = ask(
        client, f"items/{protected_place['key']}", recording=protected_place["recording"]
    )
    assert (
        protected_item["encrypted"],
        protected_item["protection"],
        protected_item["header_only"],
    ) == (True, "encrypted", True)
    protected_fields = flatten(protected_item["fields"])
    assert protected_fields.get("access_restricted") is True
    assert protected_fields.get("protected") is True
    assert "clear outer headers" in (protected_item.get("reason") or "")

    ras_place = by_second[20]
    ras_row = rows[ras_place["key"]]
    assert (ras_row["encrypted"], ras_row["protection"], ras_row["header_only"]) == (
        False,
        "access_restricted",
        False,
    )
    ras_item = ask(client, f"items/{ras_place['key']}", recording=ras_place["recording"])
    assert (ras_item["encrypted"], ras_item["protection"], ras_item["header_only"]) == (
        False,
        "access_restricted",
        False,
    )
    assert flatten(ras_item["fields"]).get("access_restricted") is True

    weak_place = by_second[30]
    weak_row = rows[weak_place["key"]]
    assert (weak_row["encrypted"], weak_row["protection"], weak_row["header_only"]) == (
        False,
        "default_key",
        False,
    )
    weak_item = ask(client, f"items/{weak_place['key']}", recording=weak_place["recording"])
    assert (weak_item["encrypted"], weak_item["protection"]) == (False, "default_key")

    assert {
        row["key"]
        for row in ask(client, "search", q=f"{query} protection:encrypted", limit="50")["items"]
    } == {protected_place["key"]}
    assert {
        row["key"]
        for row in ask(client, "search", q=f"{query} protection:access_restricted", limit="50")[
            "items"
        ]
    } == {ras_place["key"]}
    assert {
        row["key"]
        for row in ask(client, "search", q=f"{query} protection:default_key", limit="50")["items"]
    } == {weak_place["key"]}


def test_conversation_card_protection_follows_matching_call(world: World) -> None:
    made = data.Recording("protection-conversation", "EX-Receiver", START, data.TRUNKED)
    made.add(
        "calls", "dmr", 10, seconds=4, status="ok", source="EX-A",
        talkgroup="EX-G", group=True, slot=1, code="CC 1",
    )  # fmt: skip
    made.add(
        "calls", "dmr", 15, seconds=4, status="ok", source="EX-A",
        talkgroup="EX-G", group=True, slot=1, code="CC 1",
        protected=True, key_source="default", protection="default_key",
    )  # fmt: skip
    load(world, made)
    catch_up(world)
    with world.pg.transaction():
        world.pg.execute("SET LOCAL search_path=radio,public")
        listen_conversations.rebuild(world.pg, replica=True)
    client = world.browser()
    by_second = places(world, made)

    [card] = ask(client, "calls/conversations")["items"]
    assert card["calls"] == 2
    assert card["key"] == by_second[10]["key"]
    assert (card["protection"], card["encrypted"], card["header_only"]) == (
        "clear",
        False,
        False,
    )
    opened = ask(client, f"items/{card['key']}", recording=card["recording"])
    assert opened["protection"] == card["protection"] == "clear"

    [matched] = ask(
        client,
        "calls/conversations",
        filter=json.dumps({"protections": ["default_key"]}),
    )["items"]
    assert matched["calls"] == 2
    assert matched["key"] == by_second[15]["key"]
    assert (matched["protection"], matched["encrypted"], matched["header_only"]) == (
        "default_key",
        False,
        False,
    )
    assert matched.get("key_source") == "default"
    item = ask(client, f"items/{matched['key']}", recording=matched["recording"])
    assert (item["protection"], item["header_only"], item.get("key_source")) == (
        matched["protection"],
        matched["header_only"],
        matched.get("key_source"),
    )
