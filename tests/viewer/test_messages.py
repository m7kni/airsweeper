"""Handset texts with missing parts, through the real command and database."""

import asyncio
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen
from uuid import UUID

import pytest
from psycopg.types.json import Jsonb

from airsweeper import listen_search
from airsweeper.viewer import migrate
from airsweeper.viewer.api import messages as api
from tests.viewer import data
from tests.viewer.data import messages, servers
from tests.viewer.test_edits import World, world
from tests.viewer.test_refresh import catch_up, load

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def test_message_preview_uses_item_policy() -> None:
    """Exercise the list projection with a known encrypted item at the database seam."""
    key = "a" * 64
    recording = UUID(int=2)
    row = {
        "key": key, "recording": recording.hex, "type": "dmr-data", "title": "Example radio",
        "t": "2025-10-28T12:00:00Z", "checked": "passed", "encrypted": True,
        "matched": [{"asked": "example", "in": ["field"]}],
    }  # fmt: skip
    cursor = AsyncMock()
    cursor.fetchall.return_value = [{
        "key": key, "recording": recording, "kind": "message", "encrypted": True,
        "fields": None, "path": None, "mp3": None, "text": "Example message",
    }]  # fmt: skip
    cursor.__aenter__.return_value = cursor
    conn = Mock()
    conn.cursor.return_value = cursor

    asyncio.run(api._previews(conn, [row], "messages"))

    assert row["matched"] == [], "Message preview did not use the item policy."
    assert row["text"] is None and row["text_state"] == "hidden"
    assert row["t"] == "2025-10-28T12:00:00Z" and row["title"] == "Example radio"
    assert row["checked"] == "passed"


def test_messages_sort_binds_the_cursor(tmp_path: Path) -> None:
    if os.getenv("TEST_PARADEDB") != "1":
        pytest.skip("set TEST_PARADEDB=1 with Docker and the search extra")
    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
        listen_search.initialise(pg)
        recording, keys = messages.load(pg, tmp_path)
        reader = servers.reader(pg, dsn)
        with pg.transaction():
            for group in migrate.SCHEMAS:
                migrate.apply(pg, group)
            migrate._let_read(pg, servers.READER)
        with servers.viewer(tmp_path, reader) as url:
            asked = json.dumps({"recordings": [recording], "types": ["dmr-data"]})

            def get(path="messages", **params):
                query = urlencode({"filter": asked, **params})
                with urlopen(f"{url}api/v1/{path}?{query}", timeout=5) as response:
                    return json.load(response)

            first = get(sort="oldest", limit=1)
            assert [row["key"] for row in first["items"]] == [keys[9]], (
                "Messages ignored oldest sort"
            )
            assert first["after"]
            for changed in ({"sort": "frequency"}, {"sort": "oldest", "filter": "{}"}):
                with pytest.raises(HTTPError) as error:
                    get(after=first["after"], **changed)
                with error.value as reply:
                    assert reply.code == 409 and json.load(reply)["error"]["code"] == "other_search"
            last = get(sort="oldest", after=first["after"], limit=20)
            assert [row["key"] for row in last["items"]] == [keys[10]]
            assert last["after"] is None
            assert (
                get("search/count", filter=json.dumps(first["filter"]), marker=first["marker"])[
                    "count"
                ]
                == 2
            )

            # Both rows have the same frequency. The time tie-break still gives each row once.
            tied = get(sort="frequency", limit=1)
            [newest] = tied["items"]
            [oldest] = get(sort="frequency", after=tied["after"])["items"]
            assert newest["freq_hz"] == oldest["freq_hz"]
            assert (newest["key"], oldest["key"]) == (keys[10], keys[9])

            # The default order and its legacy spelling still accept the same cursor.
            default = get(limit=1)
            assert [row["key"] for row in default["items"]] == [keys[10]]
            assert [row["key"] for row in get(sort="-t", after=default["after"])["items"]] == [
                keys[9]
            ]
            with pytest.raises(HTTPError) as error:
                get(sort="recipient")
            with error.value as reply:
                assert reply.code == 400 and json.load(reply)["error"]["code"] == "bad_sort"


def test_handset_texts_keep_header_state_without_inventing_text(tmp_path: Path) -> None:
    if os.getenv("TEST_PARADEDB") != "1":
        pytest.skip("set TEST_PARADEDB=1 with Docker and the search extra")
    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
        listen_search.initialise(pg)
        recording, keys = messages.load(pg, tmp_path)
        reader = servers.reader(pg, dsn)
        with pg.transaction():
            for group in migrate.SCHEMAS:
                migrate.apply(pg, group)
            migrate._let_read(pg, servers.READER)
        with servers.viewer(tmp_path, reader) as url:

            def get(path, **params):
                with urlopen(f"{url}api/v1/{path}?{urlencode(params)}", timeout=5) as response:
                    return json.load(response)

            asked = {"recordings": [recording], "types": ["dmr-data"]}
            reply = get("messages", filter=json.dumps(asked), limit=1)
            [incomplete] = reply["items"]
            assert incomplete["key"] == keys[10] and incomplete["recording"] == recording
            assert incomplete["checked"] == "passed" and incomplete["payload_state"] == "incomplete"
            assert incomplete["text"] is None and incomplete["text_state"] == "absent"
            assert [(p["role"], p["id"]) for p in incomplete["identities"]] == [
                ("receiver", "dmr-radio::EX-M05"), ("sender", "dmr-radio::EX-M04"),
            ]  # fmt: skip
            asked = json.dumps(reply["filter"])
            [complete] = get("messages", filter=asked, after=reply["after"])["items"]
            assert complete["key"] == keys[9] and complete["recording"] == recording
            assert complete["payload_state"] == "complete" and complete["text"] == "Windmill ready"
            assert get("search/count", filter=asked, marker=reply["marker"])["count"] == 2
            assert [r["key"] for r in get("search", filter=asked)["items"]] == [keys[10], keys[9]]

            # Even if a stored document names its own recording, neither reader may return it.
            pg.execute(
                """UPDATE radio.document d SET text=r.path FROM radio.event e
                JOIN radio.recording r ON r.id=e.recording_id
                WHERE d.event_id=e.id AND e.event_key=%s""",
                (keys[9],),
            )
            [_, hidden] = get("messages", filter=asked)["items"]
            assert hidden["text_state"] == "hidden" and hidden["text"] is None
            [part] = get(f"items/{keys[9]}", recording=recording)["texts"]
            assert part["hidden"] and part["text"] is None

            pg.execute(
                """UPDATE radio.document d SET text=%s FROM radio.event e
                WHERE d.event_id=e.id AND e.event_key=%s""",
                ("Windmill ready", keys[9]),
            )
            for fields in ({"protected": True}, {"decoded": {"protected": True}}):
                pg.execute(
                    "UPDATE radio.event SET fields=%s WHERE event_key=%s", (Jsonb(fields), keys[9])
                )
                [_, row] = get("messages", filter=asked)["items"]
                detail = get(f"items/{keys[9]}", recording=recording)
                assert row["encrypted"] == detail["encrypted"], "Messages and item state differ."
                assert row["encrypted"] and row["payload_state"] == "encrypted"
                assert row["text"] is None and row["text_state"] == "hidden" and not detail["texts"]
                assert (row["key"], row["recording"]) == (keys[9], recording)
                assert row["identities"] == complete["identities"]


def test_protocol_lists_include_new_families(world: World) -> None:
    rec = data.Recording(
        "message-families", "EX-Radio", datetime(2025, 1, 1, tzinfo=UTC), data.SENSOR
    )
    rec.heard("ermes", 1, decoded={
        "country_code": 99, "operator_code": 3, "paging_area": 7, "zone": 2,
        "messages": [{"local_address": 1234, "initial_address": 77, "batch": 2}],
    })  # fmt: skip
    reports = (
        ("inmarsat-c", {"satellite": 0, "station": 5, "variant": "bulletin", "network_version": 1}),
        ("inmarsat-aero-1200", {"signal_units": 4, "variant": "aero"}),
        ("dab", {"eid": 1, "ensemble_label": "EX Ensemble", "service_labels": ["EX One"]}),
        ("rds", {"pi": "EX01", "ps": "EX Service", "pty": 1, "station": "EX Station"}),
        ("gsm", {"mcc": "001", "mnc": "01", "lac": 1, "cell_id": 2}),
        ("ble-adv", {"pdu_type": "ADV_IND", "adva": "EX:01"}),
        ("ramses2", {"opcode": "02", "addresses": ["EX-A"]}),
        ("e9ca", {"subtype": "sensor_data", "counter": 3, "key_source": "default"}),
        ("mains-energy", {"device_type": 1, "voltage_v": 230, "frequency_hz": 50}),
    )
    for second, (mode, fields) in enumerate(reports, start=2):
        rec.heard(mode, second, decoded=fields)
    rec.add("observations", "dvb-t2", 20, facts={"cell_id": 4660, "network_id": 9029})
    load(world, rec)
    catch_up(world)
    client = world.browser()

    pages = client.get(
        "/api/v1/messages", params={"filter": json.dumps({"message_group": "pages"})}
    ).json()
    assert [row["type"] for row in pages["items"]] == ["ermes"]
    found = client.get(
        "/api/v1/messages", params={"filter": json.dumps({"message_group": "reports"})}
    ).json()
    by_type = {row["type"]: row for row in found["items"]}
    assert {mode for mode, _ in reports} <= by_type.keys()
    assert by_type["inmarsat-c"]["report"] == "Network version: 1"
    assert {part["label"] for part in by_type["inmarsat-c"]["summary"]} >= {
        "Satellite",
        "Station",
    }
    assert {part["label"] for part in by_type["dab"]["summary"]} >= {"Ensemble", "Name"}
    assert by_type["dvb-t2"]["summary"] == [
        {"name": "facts.cell_id", "label": "Cell", "value": "4660"},
        {"name": "facts.network_id", "label": "Network", "value": "9029"},
    ]
    assert by_type["dvb-t2"]["report"] == "Cell: 4660 · Network: 9029"


def test_threads_match_roles_and_withhold_stored_paths(tmp_path: Path) -> None:
    if os.getenv("TEST_PARADEDB") != "1":
        pytest.skip("set TEST_PARADEDB=1 with Docker and the search extra")
    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
        listen_search.initialise(pg)
        threads, texts = messages.load_threads(pg, tmp_path)
        roles, role_keys = messages.load_pair_roles(pg, tmp_path)
        named = texts[messages.THREAD_TEXTS["pocsag"][0]]
        pg.execute(
            """UPDATE radio.document d SET text=r.path FROM radio.event e
            JOIN radio.recording r ON r.id=e.recording_id
            WHERE d.event_id=e.id AND e.event_key=%s""",
            (named,),
        )
        reader = servers.reader(pg, dsn)
        with pg.transaction():
            for group in migrate.SCHEMAS:
                migrate.apply(pg, group)
            migrate._let_read(pg, servers.READER)
        with servers.viewer(tmp_path, reader) as url:

            def get(path: str, **params):
                with urlopen(f"{url}api/v1/{path}?{urlencode(params)}", timeout=5) as reply:
                    return json.load(reply)

            def thread(recording: str, key: str, **params):
                return get(f"items/{key}/thread", recording=recording, **params)

            # A document naming its own recording path stays hidden in the thread, as in the item.
            found = thread(threads, texts[messages.THREAD_TEXTS["pocsag"][1]])
            by_key = {item["key"]: item for item in found["items"]}
            assert by_key[named]["text"] is None and by_key[named]["text_state"] == "hidden"
            assert "example-threads.iq" not in json.dumps(found)
            [part] = get(f"items/{named}", recording=threads)["texts"]
            assert part["hidden"] and part["text"] is None

            # A direct thread follows the pair in both directions, never a third party.
            pair = thread(roles, role_keys["A to B"])
            assert pair["thread"]["by"] == "party"
            assert [one["text"] for one in pair["items"]] == [
                "A to B",
                "B to A",
                "A to B again",
            ]
            reverse = thread(roles, role_keys["B to A"])
            assert [one["key"] for one in reverse["items"]] == [one["key"] for one in pair["items"]]
            third = thread(roles, role_keys["B to C"])
            assert [one["text"] for one in third["items"]] == ["B to C", "C to B"]
            assert "A to B" not in json.dumps(third)

            # A group thread only matches the group as recipient, not when it is the sender.
            group = thread(roles, role_keys["to group one"])
            assert group["thread"]["by"] == "recipient"
            assert [one["text"] for one in group["items"]] == ["to group one", "to group two"]
            assert "from group" not in json.dumps(group)


def test_message_threads_follow_recipient_or_pair_and_redact(tmp_path: Path) -> None:
    if os.getenv("TEST_PARADEDB") != "1":
        pytest.skip("set TEST_PARADEDB=1 with Docker and the search extra")
    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
        listen_search.initialise(pg)
        recording, keys = messages.load_threads(pg, tmp_path)
        reader = servers.reader(pg, dsn)
        with pg.transaction():
            for group in migrate.SCHEMAS:
                migrate.apply(pg, group)
            migrate._let_read(pg, servers.READER)
        with servers.viewer(tmp_path, reader) as url:

            def thread(text: str, **params):
                key = keys[text]
                query = urlencode({"recording": recording, **params})
                with urlopen(f"{url}api/v1/items/{key}/thread?{query}", timeout=5) as reply:
                    return json.load(reply)

            for protocol, texts in messages.THREAD_TEXTS.items():
                first, second, third, _other = texts
                found = thread(second)
                assert found["several"] is False
                assert found["thread"]["type"] == protocol
                assert found["current"] == {"key": keys[second], "recording": recording}
                assert [one["text"] for one in found["items"]] == [first, second, third], protocol
                assert [one["key"] for one in found["items"]] == [
                    keys[first],
                    keys[second],
                    keys[third],
                ]
                assert [one["current"] for one in found["items"]] == [False, True, False]
                assert found["items"][1]["text_state"] == "available"
                assert found["items"][1]["identities"]
                assert found["items"][1]["meta"], protocol

            pager = thread(messages.THREAD_TEXTS["pocsag"][1])["items"][1]
            assert (pager["meta"]["function"], pager["meta"]["speed"]) == (1, 1200)
            dmr = thread(messages.THREAD_TEXTS["dmr-data"][1])["items"][1]
            assert dmr["payload_state"] == "complete" and dmr["meta"]["blocks"] == 3
            mesh = thread(messages.THREAD_TEXTS["meshtastic"][1])["items"][1]
            assert mesh["meta"]["hop_limit"] == 2
            tetra = thread(messages.THREAD_TEXTS["tetra"][1])["items"][1]
            assert tetra["meta"]["pdu_type"] == "SDS"

            # One item bounded to itself still reports the thread around it.
            alone = thread(messages.THREAD_TEXTS["pocsag"][1], limit=1)
            assert [one["key"] for one in alone["items"]] == [
                keys[messages.THREAD_TEXTS["pocsag"][1]]
            ]

            # A later encrypted verdict hides the payload and raw bytes in the same thread.
            secret = keys[messages.THREAD_TEXTS["pocsag"][1]]
            pg.execute("UPDATE radio.event SET encrypted=true WHERE event_key=%s", (secret,))
            hidden = thread(messages.THREAD_TEXTS["pocsag"][1])["items"][1]
            assert hidden["encrypted"] is True and hidden["text"] is None
            assert hidden["text_state"] == "hidden"
            assert hidden["meta"] == {"function": 1, "type": "pocsag"}
            assert messages.THREAD_TEXTS["pocsag"][1] not in json.dumps(hidden)
