"""Full-selection packet exports and the JSONL and PCAPNG formats, in headless Chromium."""

from __future__ import annotations

import json
import re
import struct
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import Page, expect

from airsweeper import listen_search, listen_store
from tests.viewer import data
from tools.viewer.check_search import prepare
from tools.viewer.run import Viewer

EDITS = True
SECRET = b"WITHHELD-FRAME"


def _load(viewer: Viewer) -> None:
    made = data.Recording(
        "packet-export", "EX-Receiver-7", datetime(2026, 5, 1, tzinfo=UTC), 433_000_000
    )
    made.heard(
        "ax25", 10, True, check="example", snr_db=4,
        decoded={
            "type": "UI", "source": "EX01", "destination": "EX02", "path": ["EX03"],
            "frame_hex": "aabbccdd", "protection": "obfuscated",
            "parties": [
                {"scheme": "callsign", "role": "sender", "value": "EX01"},
                {"scheme": "callsign", "role": "receiver", "value": "EX02"},
            ],
            "measurements": [{"name": "level", "unit": "dB", "value": 3}],
        },
    )  # fmt: skip
    made.heard(
        "ax25", 20, True, check="example", snr_db=8,
        decoded={"type": "UI", "source": "EX04", "destination": "EX05", "frame_hex": "eeff0011"},
    )  # fmt: skip
    made.heard(
        "ax25", 30, True, check="example", snr_db=12,
        decoded={"type": "UI", "source": "EX06", "destination": "EX07", "frame_hex": SECRET.hex()},
    )  # fmt: skip
    made.heard(
        "ax25", 40, True, check="example", snr_db=16,
        decoded={"type": "UI", "source": "EX-NO"},
    )  # fmt: skip
    with TemporaryDirectory() as folder:
        path = Path(folder) / "packet-export.db"
        with listen_store.run(path, {}) as (db, run):
            listen_store.insert(db, run, data.AUDIO, made.rows, made.source)
        listen_search.sync(viewer.pg, path)
    viewer.pg.execute(
        "UPDATE radio.event SET encrypted=true WHERE raw=decode(%s,'hex')", (SECRET.hex(),)
    )
    prepare(viewer)


def _blocks(content: bytes) -> list[tuple[int, bytes]]:
    blocks = []
    pos = 0
    while pos < len(content):
        kind, total = struct.unpack_from("<II", content, pos)
        assert total >= 12 and total % 4 == 0
        assert struct.unpack_from("<I", content, pos + total - 4)[0] == total
        blocks.append((kind, content[pos + 8 : pos + total - 4]))
        pos += total
    assert pos == len(content)
    return blocks


def _pcapng(content: bytes) -> tuple[list[int], list[bytes]]:
    blocks = _blocks(content)
    assert blocks[0][0] == 0x0A0D0D0A
    assert struct.unpack_from("<I", blocks[0][1], 0)[0] == 0x1A2B3C4D
    interfaces = [struct.unpack_from("<H", body, 0)[0] for kind, body in blocks if kind == 1]
    packets = []
    for kind, body in blocks:
        if kind == 6:
            interface, _high, _low, caplen, origlen = struct.unpack_from("<IIIII", body, 0)
            assert caplen == origlen
            packets.append(body[20 : 20 + caplen])
            assert interfaces[interface] == 3
    return interfaces, packets


def _dialog(page: Page, viewer: Viewer, keys_only: bool, format_: str):
    if keys_only:
        viewer.tab_to(page, page.get_by_role("button", name="Export all matching packets"))
        page.keyboard.press("Enter")
        expect(page.get_by_label("Format")).to_be_focused()
        page.keyboard.press("End")  # PCAPNG is the last format
        viewer.tab_to(
            page, page.get_by_role("dialog").get_by_role("button", name="Export", exact=True)
        )
        return None
    page.get_by_role("button", name="Export all matching packets").click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_label("Format").select_option(format_)
    return dialog


def _export(page: Page, viewer: Viewer, keys_only: bool, format_: str):
    dialog = _dialog(page, viewer, keys_only, format_)
    with page.expect_download(timeout=20_000) as waiting:
        if keys_only:
            page.keyboard.press("Enter")
        else:
            dialog.get_by_role("button", name="Export", exact=True).click()
    return waiting.value


def check(page: Page, viewer: Viewer) -> None:
    _load(viewer)
    page.goto(f"{viewer.url}#/packets?type=ax25")
    table = page.get_by_role("table", name="Packets", exact=True)
    expect(table.locator("tbody tr")).to_have_count(4)
    expect(page.get_by_text("4 packets", exact=True)).to_be_visible()

    json_file = _export(page, viewer, False, "json")
    assert re.fullmatch(r"airsweeper-4-items-\d{8}T\d{6}Z\.json", json_file.suggested_filename)
    rows = json.loads(json_file.path().read_text())["items"]
    assert len(rows) == 4
    by_raw = {row["raw_hex"]: row for row in rows if row["raw_hex"]}
    assert set(by_raw) == {"aabbccdd", "eeff0011"}
    assert by_raw["aabbccdd"]["fields"]["decoded"]["protection"] == "obfuscated"
    assert by_raw["aabbccdd"]["measurements"]["level"]["value"] == 3
    assert {one["value"] for one in by_raw["aabbccdd"]["identities"]} == {"EX01", "EX02"}
    assert all("encrypted" in row for row in rows)
    assert SECRET.hex() not in json_file.path().read_text()

    jsonl_file = _export(page, viewer, False, "jsonl")
    assert jsonl_file.suggested_filename.endswith(".jsonl")
    lines = jsonl_file.path().read_text().splitlines()
    assert len(lines) == 4 and all(isinstance(json.loads(line), dict) for line in lines)
    assert [json.loads(line)["key"] for line in lines] == [row["key"] for row in rows]

    pcap_file = _export(page, viewer, False, "pcapng")
    assert pcap_file.suggested_filename.endswith(".pcapng")
    content = pcap_file.path().read_bytes()
    interfaces, packets = _pcapng(content)
    assert 3 in interfaces and len(packets) == 2
    assert {bytes.fromhex("aabbccdd"), bytes.fromhex("eeff0011")} == set(packets)
    assert SECRET not in content
    card = page.locator("#exports article").filter(has_text="4 items as PCAPNG")
    expect(card.get_by_role("status")).to_contain_text("2 frames skipped")

    for query, source in (
        ("q=EX04", "EX04"),
        ("id=EX02", "EX01"),
        ("field.source=EX04", "EX04"),
        ("snr_min=15", "EX-NO"),
    ):
        page.goto(f"{viewer.url}#/packets?type=ax25&{query}")
        expect(table.locator("tbody tr")).to_have_count(1)
        made = _export(page, viewer, False, "json")
        rows = json.loads(made.path().read_text())["items"]
        assert [row["fields"]["decoded"]["source"] for row in rows] == [source]


def keyboard(page: Page, viewer: Viewer) -> None:
    _load(viewer)
    page.goto(f"{viewer.url}#/packets?type=ax25")
    expect(page.get_by_role("table", name="Packets", exact=True).locator("tbody tr")).to_have_count(
        4
    )
    expect(page.get_by_text("4 packets", exact=True)).to_be_visible()
    pcap_file = _export(page, viewer, True, "pcapng")
    content = pcap_file.path().read_bytes()
    _interfaces, packets = _pcapng(content)
    assert len(packets) == 2 and SECRET not in content
