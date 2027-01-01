"""The frame byte inspector, span overlays, Bit Bench handoff and raw JSON toggle."""

from __future__ import annotations

import json
import re
from typing import Any

from playwright.sync_api import Locator, Page, expect

from tools.viewer.check_search import prepare
from tools.viewer.run import Viewer

RAMSES = bytes([0x41, *range(1, 10), 0x00, 0x31, 0x08, 0x02, 0x42, 0x43, 0x00])
ZWAVE = bytes([0x41, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 12, 0x08, 0x42, 0x43, 0x00])
BIDCOS = bytes([12, *range(1, 15)])
WMBUS = bytes([14, *range(1, 12), 0x78, 0x42, 0x43, 0x44, 0x45, 0x00, 0x00])
LARGE = bytes(range(256)) + bytes(range(44))

LABELS = {
    "ramses2": ("Header", "Address 1", "Opcode", "Body length", "Payload", "Checksum"),
    "zwave": (
        "Home ID",
        "Source",
        "Flags",
        "Sequence",
        "Length",
        "Destination",
        "Payload",
        "Checksum",
    ),
    "e9ca": ("Length", "BidCoS header", "BidCoS payload", "Checksum"),
    "wmbus": (
        "DLL length",
        "DLL control",
        "DLL manufacturer",
        "DLL address",
        "DLL version",
        "DLL medium",
        "DLL checksum",
        "CI",
        "TPL payload",
        "Block checksum",
    ),
}


def _protocol(viewer: Viewer, name: str) -> int:
    row = viewer.pg.execute("SELECT id FROM radio.protocol WHERE name=%s", (name,)).fetchone()
    if row:
        return int(row[0])
    made = viewer.pg.execute(
        "INSERT INTO radio.protocol(name,family) VALUES(%s,'kept') RETURNING id", (name,)
    ).fetchone()
    assert made is not None
    return int(made[0])


def _synthetic(viewer: Viewer) -> dict[str, tuple[str, str, bytes]]:
    prepare(viewer)
    rows = viewer.pg.execute(
        """SELECT e.event_key,r.uid FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
        WHERE e.kind='message' AND NOT e.encrypted ORDER BY e.t,e.uid LIMIT 5"""
    ).fetchall()
    assert len(rows) == 5
    made: dict[str, tuple[str, str, bytes]] = {}
    for row, (name, raw, fields) in zip(
        rows,
        (
            ("ramses2", RAMSES, {"decoded": {"frame_hex": RAMSES.hex()}}),
            (
                "zwave",
                ZWAVE,
                {
                    "decoded": {
                        "frame_hex": ZWAVE.hex(),
                        "layout": "home, source, flags, sequence, length, destination, body, XOR",
                        "variant": "R2",
                    }
                },
            ),
            ("e9ca", BIDCOS, {"decoded": {"frame_hex": BIDCOS.hex()}}),
            (
                "wmbus",
                WMBUS,
                {"decoded": {"frame_hex": WMBUS.hex(), "layout": "EN 13757-4 format A"}},
            ),
            ("example", LARGE, {}),
        ),
        strict=True,
    ):
        key, uid = row
        recording = uid.hex if hasattr(uid, "hex") else str(uid).replace("-", "")
        viewer.pg.execute(
            """UPDATE radio.event SET protocol_id=%s,raw=decode(%s,'hex'),fields=%s::jsonb,
                checked='passed',encrypted=false WHERE event_key=%s""",
            (_protocol(viewer, name), raw.hex(), json.dumps(fields), key),
        )
        made[name] = (key, recording, raw)
    return made


def _open(page: Page, viewer: Viewer, item: tuple[str, str, bytes]) -> Locator:
    page.goto("about:blank")
    page.goto(f"{viewer.url}#/calls?item={item[0]}&rec={item[1]}")
    panel = page.locator("#panel")
    expect(panel.get_by_role("button", name="JSON", exact=True)).to_be_visible()
    return panel


def _paste(page: Page) -> str:
    box = page.locator("#topq")
    box.focus()
    page.keyboard.press("ControlOrMeta+a")
    page.keyboard.press("Backspace")
    page.keyboard.press("ControlOrMeta+v")
    return box.input_value()


def _reply(page: Page, item: tuple[str, str, bytes]) -> dict[str, Any]:
    return page.evaluate(
        """async ([key, recording]) => fetch(`/api/v1/items/${key}?recording=${recording}`).then(r => r.json())""",
        [item[0], item[1]],
    )


def _pills(panel: Locator) -> str:
    return panel.locator(".hex-legend").inner_text()


def check(page: Page, viewer: Viewer) -> None:
    items = _synthetic(viewer)
    ramses = items["ramses2"]
    panel = _open(page, viewer, ramses)
    expect(panel.get_by_role("heading", name="Frame bytes", exact=True)).to_be_visible()
    inspector = panel.locator(".hex-inspector")
    expect(inspector).to_be_visible()
    expect(inspector.locator(".hex-size")).to_have_text("17 bytes · 136 bits")
    expect(inspector.locator('.hex-byte[data-offset="0"]')).to_have_text("41")
    expect(inspector.locator('.hex-ascii-char[data-offset="0"]')).to_have_text("A")
    expect(inspector.locator(".hex-offset").first).to_have_text("0000")
    # The inspector collapses to 8 bytes per row when its container is narrow.
    page.evaluate("document.body.style.setProperty('--detail-width', '400px')")
    expect(inspector.locator(".hex-row").first).to_have_css("display", "block")
    expect(inspector.locator(".hex-offset-second").first).to_be_visible()
    page.evaluate("document.body.style.setProperty('--detail-width', '600px')")
    expect(inspector.locator(".hex-row").first).to_have_css("display", "flex")
    expect(inspector.locator(".hex-offset-second").first).to_be_hidden()
    page.evaluate("document.body.style.setProperty('--detail-width', '410px')")
    for label in LABELS["ramses2"]:
        assert label in _pills(panel), label
    # Synchronised hex/ASCII hover and value readout.
    hex0 = inspector.locator('.hex-byte[data-offset="0"]')
    ascii0 = inspector.locator('.hex-ascii-char[data-offset="0"]')
    hex0.hover()
    expect(ascii0).to_have_class(re.compile(r"\bis-hover\b"))
    readout = inspector.locator(".hex-readout")
    expect(readout).to_contain_text("Offset 0000")
    expect(readout).to_contain_text("dec 65")
    expect(readout).to_contain_text("hex 41")
    expect(readout).to_contain_text("bin 01000001")
    ascii1 = inspector.locator('.hex-ascii-char[data-offset="1"]')
    hex1 = inspector.locator('.hex-byte[data-offset="1"]')
    ascii1.hover()
    expect(hex1).to_have_class(re.compile(r"\bis-hover\b"))
    # Span pills highlight their bytes and show a hover label; clicking selects the range.
    page.mouse.move(0, 0)
    opcode = inspector.get_by_role("button", name=re.compile("^Opcode,"))
    opcode.hover()
    expect(inspector.locator('.hex-byte[data-offset="11"]')).to_have_class(
        re.compile(r"\bis-span-hover\b")
    )
    expect(readout).to_contain_text("Opcode")
    opcode.click()
    expect(readout).to_contain_text("Offsets 000B-000C (2 bytes)")
    expect(inspector.locator('.hex-byte[data-offset="11"]')).to_have_class(
        re.compile(r"\bis-selected\b")
    )
    # Copy formats, download and Bit Bench handoff.
    raw_hex = ramses[2].hex()
    ascii = "".join(chr(b) if 32 <= b < 127 else "." for b in ramses[2])
    for name, expected in (
        ("Copy hex", raw_hex),
        ("Copy spaced", " ".join(raw_hex[i : i + 2] for i in range(0, len(raw_hex), 2))),
        ("Copy ASCII", ascii),
    ):
        inspector.get_by_role("button", name=name, exact=True).click()
        expect(inspector.get_by_role("status")).to_have_text("Copied.")
        assert _paste(page) == expected, name
    with page.expect_download() as wait:
        inspector.get_by_role("button", name="Download .bin", exact=True).click()
    download = wait.value
    assert download.suggested_filename == f"{ramses[0][:12]}.bin"
    assert download.path().read_bytes() == ramses[2]
    inspector.get_by_role("button", name="Open in Bit Bench", exact=True).click()
    bench = panel.locator(".hex-bench")
    bits = "".join(f"{byte:08b}" for byte in ramses[2])
    expect(bench.locator('textarea[aria-label="Sliced bits"]')).to_have_value(bits)
    expect(bench.locator('textarea[aria-label="Working bits"]')).to_have_value(bits)
    # Raw JSON toggle and Copy JSON show exactly the disclosed item reply.
    expect(panel.locator(".json-panel")).to_be_hidden()
    panel.get_by_role("button", name="JSON", exact=True).click()
    expect(panel.locator(".json-panel")).to_be_visible()
    reply = _reply(page, ramses)
    assert json.loads(panel.locator(".json-view").inner_text()) == reply
    labels = [span["label"] for span in reply["spans"]]
    assert len(labels) == 9 and all(label in labels for label in LABELS["ramses2"])
    panel.get_by_role("button", name="Copy JSON", exact=True).click()
    expect(panel.locator(".json-status")).to_have_text("Copied.")
    assert json.loads(_paste(page)) == reply
    panel.get_by_role("button", name="Structured", exact=True).click()
    expect(panel.locator(".json-panel")).to_be_hidden()
    # Deterministic protocol spans for the other invented frames.
    for protocol, offset, label in (
        ("zwave", 4, "Source"),
        ("e9ca", 1, "BidCoS header"),
        ("wmbus", 12, "CI"),
    ):
        item = items[protocol]
        panel = _open(page, viewer, item)
        inspector = panel.locator(".hex-inspector")
        expect(inspector.locator(".hex-size")).to_have_text(
            f"{len(item[2])} bytes · {len(item[2]) * 8} bits"
        )
        legend = _pills(panel)
        for expected in LABELS[protocol]:
            assert expected in legend, (protocol, expected)
        byte = inspector.locator(f'.hex-byte[data-offset="{offset}"]')
        expect(byte).to_have_attribute("data-group", re.compile(r"\w+"))
        page.mouse.move(0, 0)
        byte.hover()
        expect(inspector.locator(".hex-readout")).to_contain_text(label)
    # A large frame is one click away, not hidden below storage internals.
    large = items["example"]
    panel = _open(page, viewer, large)
    summary = panel.locator("summary", has_text="Frame bytes (300 bytes)")
    expect(summary).to_be_visible()
    expect(panel.locator(".hex-inspector")).to_be_hidden()
    summary.click()
    expect(panel.locator(".hex-inspector")).to_be_visible()
    expect(panel.locator(".hex-size")).to_have_text("300 bytes · 2400 bits")
    # An encrypted item never exposes withheld bytes or spans.
    encrypted = viewer.pg.execute(
        "SELECT e.event_key,r.uid FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id WHERE e.encrypted ORDER BY e.t,e.uid LIMIT 1"
    ).fetchone()
    assert encrypted
    item = (encrypted[0], encrypted[1].hex, b"")
    panel = _open(page, viewer, item)
    expect(panel.locator(".hex-inspector")).to_have_count(0)
    expect(panel.get_by_role("button", name="Open in Bit Bench")).to_have_count(0)
    panel.get_by_role("button", name="JSON", exact=True).click()
    protected = json.loads(panel.locator(".json-view").inner_text())
    assert protected["raw"] is None and protected["spans"] == []


def keyboard(page: Page, viewer: Viewer) -> None:
    items = _synthetic(viewer)
    ramses = items["ramses2"]
    panel = _open(page, viewer, ramses)
    inspector = panel.locator(".hex-inspector")
    json_button = panel.get_by_role("button", name="JSON", exact=True)
    viewer.tab_to(page, json_button, most=400)
    page.keyboard.press("Enter")
    expect(panel.locator(".json-panel")).to_be_visible()
    reply = _reply(page, ramses)
    assert json.loads(panel.locator(".json-view").inner_text()) == reply
    copy_json = panel.get_by_role("button", name="Copy JSON", exact=True)
    viewer.tab_to(page, copy_json, most=400)
    page.keyboard.press("Enter")
    expect(panel.locator(".json-status")).to_have_text("Copied.")
    structured = panel.get_by_role("button", name="Structured", exact=True)
    viewer.tab_to(page, structured, most=400)
    page.keyboard.press("Enter")
    expect(panel.locator(".json-panel")).to_be_hidden()
    copy_hex = inspector.get_by_role("button", name="Copy hex", exact=True)
    viewer.tab_to(page, copy_hex, most=400)
    page.keyboard.press("Enter")
    expect(inspector.get_by_role("status")).to_have_text("Copied.")
    assert _paste(page) == ramses[2].hex()
    opcode = inspector.get_by_role("button", name=re.compile("^Opcode,"))
    viewer.tab_to(page, opcode, most=400)
    page.keyboard.press("Enter")
    expect(inspector.locator(".hex-readout")).to_contain_text("Opcode")
    expect(inspector.locator('.hex-byte[data-offset="11"]')).to_have_class(
        re.compile(r"\bis-selected\b")
    )
    open_bench = inspector.get_by_role("button", name="Open in Bit Bench", exact=True)
    viewer.tab_to(page, open_bench, most=400)
    page.keyboard.press("Enter")
    bits = "".join(f"{byte:08b}" for byte in ramses[2])
    expect(panel.locator('.hex-bench textarea[aria-label="Sliced bits"]')).to_have_value(bits)
