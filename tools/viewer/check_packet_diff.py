"""Packet diff, compare with previous, burst collapsing and related sequence inspection."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from playwright.sync_api import Page, expect

from airsweeper import listen_search, listen_store
from tests.viewer import data
from tools.viewer.check_search import prepare, settled, visit
from tools.viewer.run import Viewer


def _recording() -> data.Recording:
    rec = data.Recording("packet-diff", "EX-Diff", datetime(2026, 4, 1, tzinfo=UTC), data.SENSOR)
    mesh = [
        {"scheme": "meshtastic", "value": "EX-MS1", "role": "sender"},
        {"scheme": "meshtastic", "value": "EX-MS2", "role": "receiver"},
    ]
    for second, channel, snr, hop, raw, extra, value, frame_type in (
        (10, 0, 10, 4, "aabbccdd", {"old_only": "gone"}, 20.0, "data"),
        (11.2, 1, 16, 3, "aabbccde", {"new_only": "added"}, 22.5, "ACK"),
        (12.4, 0, 12, 1, "aabbccdf", {}, 21.0, "PHY frame"),
    ):
        rec.heard(
            "meshtastic", second, snr_db=snr, channel=channel,
            decoded={
                "type": frame_type, "source": "EX-MS1", "destination": "EX-MS2",
                "packet_id": 7, "hop_start": 4, "hop_limit": hop, "portnum": 3,
                "frame_hex": raw, **extra,
            },
            parties=mesh,
            measurements=[{"name": "temperature_C", "unit": "°C", "value": value}],
        )  # fmt: skip
    burst = [{"scheme": "lora", "value": "EX-BURST", "role": "sender"}]
    for second, snr, raw in (
        (100, 8, "01020304"),
        (100.5, 21, "01020305"),
        (101, 12, "01020306"),
        (120, 9, "01020307"),
    ):
        rec.heard(
            "lora", second, snr_db=snr,
            decoded={"type": "PHY frame", "source": "EX-BURST", "text": "Example burst", "frame_hex": raw},
            parties=burst,
        )  # fmt: skip
    return rec


def _identity_recording() -> data.Recording:
    rec = data.Recording(
        "packet-identities", "EX-Ident", datetime(2026, 4, 1, tzinfo=UTC), data.SENSOR
    )
    for second, sender, destination in (
        (20, "EX-MS1", "EX-MS2"),
        (21, "EX-MS1", "EX-MS3"),
    ):
        rec.heard(
            "meshtastic", second, snr_db=10,
            decoded={
                "type": "PHY frame", "source": sender, "destination": destination,
                "packet_id": 11, "frame_hex": "aabbccdd",
            },
            parties=[
                {"scheme": "meshtastic", "value": sender, "role": "sender"},
                {"scheme": "meshtastic", "value": destination, "role": "receiver"},
            ],
        )  # fmt: skip
    return rec


def _position_recording() -> data.Recording:
    rec = data.Recording("packet-position", "EX-Pos", datetime(2026, 4, 1, tzinfo=UTC), data.SENSOR)
    for second, latitude in ((30, 51.5), (31, 51.6)):
        rec.add(
            "positions", "dmr-lrrp", second,
            passed=True, check="example",
            decoded={"source": "EX-POS", "altitude_m": 100, "speed_kmh": 20, "course_deg": 90},
            longitude=-0.1, latitude=latitude,
        )  # fmt: skip
    return rec


def _signal_recording() -> data.Recording:
    rec = data.Recording("packet-signals", "EX-Sig", datetime(2026, 4, 1, tzinfo=UTC), data.SENSOR)
    for second in (40, 41, 42):
        rec.add(
            "observations", "unknown", second,
            width_hz=9000, duration_s=0.5, level_db=-70, snr_db=10, modulation="fsk",
        )  # fmt: skip
    return rec


def _keys(viewer: Viewer, uid: str, protocol: str) -> list[str]:
    return [
        key
        for (key,) in viewer.pg.execute(
            """SELECT e.event_key FROM radio.event e
            JOIN radio.recording r ON r.id=e.recording_id
            JOIN radio.protocol p ON p.id=e.protocol_id
            WHERE r.uid=%s AND p.name=%s ORDER BY e.t,e.uid""",
            (uid, protocol),
        ).fetchall()
    ]


def _load(viewer: Viewer) -> tuple[str, list[str], list[str], str, list[str], str, list[str]]:
    rec = _recording()
    identity = _identity_recording()
    position = _position_recording()
    signal = _signal_recording()
    with TemporaryDirectory() as folder:
        for made in (rec, identity, position, signal):
            path = Path(folder) / f"{made.name}.db"
            with listen_store.run(path, {}) as (db, run):
                listen_store.insert(db, run, data.AUDIO, made.rows, made.source)
            listen_search.sync(viewer.pg, path)
    prepare(viewer)
    uid = rec.source["uid"][:32]
    ident_uid = identity.source["uid"][:32]
    pos_uid = position.source["uid"][:32]
    return (
        uid,
        _keys(viewer, uid, "meshtastic"),
        _keys(viewer, uid, "lora"),
        ident_uid,
        _keys(viewer, ident_uid, "meshtastic"),
        pos_uid,
        _keys(viewer, pos_uid, "dmr-lrrp"),
    )


def _check_diff(page: Page, viewer: Viewer, uid: str, mesh: list[str]) -> None:
    hop1, hop2, _hop4 = mesh
    # Without tab the compare screen chooses Packet diff when clips are absent.
    visit(page, viewer, f"#/compare?key={hop1}&recording={uid}&other={hop2}&second={uid}")
    views = page.get_by_role("navigation", name="Compare views")
    expect(views.get_by_role("link", name="Packet diff")).to_have_attribute("aria-current", "page")
    expect(page.get_by_text("Packet diff", exact=True).first).to_be_visible()
    expect(page.get_by_role("region", name="Signal A")).to_have_count(0)
    expect(page.locator('[data-delta="time"] dd')).to_have_text("+1.2 s")
    expect(page.locator('[data-delta="frequency"] dd')).to_have_text("+12.5 kHz")
    expect(page.locator('[data-delta="snr"] dd')).to_have_text("+6 dB")
    expect(page.locator('[data-delta="protocol"] dd')).to_contain_text("Meshtastic")
    expect(page.locator('[data-delta="protection"] dd')).to_contain_text("Clear")
    expect(page.locator('tr[data-field="old_only"]')).to_contain_text("Removed")
    expect(page.locator('tr[data-field="old_only"]')).to_contain_text("gone")
    expect(page.locator('tr[data-field="new_only"]')).to_contain_text("Added")
    expect(page.locator('tr[data-field="new_only"]')).to_contain_text("added")
    expect(page.locator('tr[data-field="hop_limit"]')).to_contain_text("Changed")
    expect(page.locator('tr[data-field="hop_limit"]')).to_contain_text("4")
    expect(page.locator('tr[data-field="hop_limit"]')).to_contain_text("3")
    expect(page.locator('tr[data-measurement="temperature_C"]')).to_contain_text("20 °C")
    expect(page.locator('tr[data-measurement="temperature_C"]')).to_contain_text("22.5 °C")
    expect(page.locator('tr[data-measurement="temperature_C"]')).to_contain_text("+2.5 °C")
    expect(page.locator('tr[data-field="packet_id"]')).to_contain_text("Same")
    frame_type = page.locator('tr[data-field="heard.frame_type"]')
    expect(frame_type).to_contain_text("Frame type")
    expect(frame_type).to_contain_text("Changed")
    expect(frame_type).to_contain_text("data")
    expect(frame_type).to_contain_text("ACK")
    page.get_by_role("button", name="Changed only", exact=True).click()
    expect(page.locator('tr[data-field="packet_id"]')).to_have_count(0)
    expect(page.locator('tr[data-field="old_only"]')).to_be_visible()
    expect(frame_type).to_be_visible()
    page.get_by_role("button", name="All", exact=True).click()
    expect(page.locator('tr[data-field="packet_id"]')).to_be_visible()

    table = page.get_by_role("table", name="Aligned byte and XOR diff")
    expect(
        page.get_by_text("A: 4 bytes · B: 4 bytes · 1 differing byte · 2 differing bits")
    ).to_be_visible()
    expect(table.locator('.hex-diff-byte[data-side="a"].is-diff')).to_have_count(1)
    expect(table.locator('.hex-diff-byte[data-side="b"].is-diff')).to_have_count(1)
    expect(table.locator(".xor-byte.is-diff")).to_have_count(1)
    expect(table.locator("mark.xor-bit")).to_have_count(2)
    shift = page.get_by_label("Shift B (bytes)")
    shift.fill("1")
    expect(page.get_by_text(re.compile("5 differing bytes"))).to_be_visible()
    expect(table.locator('.hex-diff-byte[data-side="a"].is-diff')).to_have_count(4)
    expect(table.locator('.hex-diff-byte[data-side="b"].is-diff')).to_have_count(4)
    expect(table.locator(".xor-byte.is-diff")).to_have_count(3)
    expect(table.locator("mark.xor-bit")).to_have_count(10)
    shift.fill("0")
    expect(
        page.get_by_text("A: 4 bytes · B: 4 bytes · 1 differing byte · 2 differing bits")
    ).to_be_visible()
    page.get_by_role("button", name="Open pair in Bit Bench", exact=True).click()
    bench = page.locator(".hex-bench")
    bits_a = "".join(f"{byte:08b}" for byte in bytes.fromhex("aabbccdd"))
    bits_b = "".join(f"{byte:08b}" for byte in bytes.fromhex("aabbccde"))
    expect(bench.locator('textarea[aria-label="Sliced bits"]')).to_have_value(bits_a)
    expect(bench.locator('textarea[aria-label="Comparison bits"]')).to_have_value(bits_b)


def _check_identity_diff(page: Page, viewer: Viewer, uid: str, keys: list[str]) -> None:
    first, second = keys
    visit(page, viewer, f"#/compare?key={first}&recording={uid}&other={second}&second={uid}")
    expect(
        page.get_by_role("navigation", name="Compare views").get_by_role("link", name="Packet diff")
    ).to_have_attribute("aria-current", "page")
    sender = page.locator('tr[data-field="identity.sender"]')
    expect(sender).to_contain_text("Same")
    expect(sender).to_contain_text("EX-MS1 on Meshtastic node")
    receiver = page.locator('tr[data-field="identity.receiver"]')
    expect(receiver).to_contain_text("Changed")
    expect(receiver).to_contain_text("EX-MS2 on Meshtastic node")
    expect(receiver).to_contain_text("EX-MS3 on Meshtastic node")
    page.get_by_role("button", name="Changed only", exact=True).click()
    expect(sender).to_have_count(0)
    expect(receiver).to_be_visible()


def _check_position_diff(page: Page, viewer: Viewer, uid: str, keys: list[str]) -> None:
    first, second = keys
    visit(page, viewer, f"#/compare?key={first}&recording={uid}&other={second}&second={uid}")
    latitude = page.locator('tr[data-field="position.latitude"]')
    expect(latitude).to_contain_text("Changed")
    expect(latitude).to_contain_text("51.5 °")
    expect(latitude).to_contain_text("51.6 °")
    expect(latitude).to_contain_text("+0.1 °")
    longitude = page.locator('tr[data-field="position.longitude"]')
    expect(longitude).to_contain_text("Same")
    page.get_by_role("button", name="Changed only", exact=True).click()
    expect(longitude).to_have_count(0)
    expect(latitude).to_be_visible()


def _check_unidentified_bursts(page: Page, viewer: Viewer) -> None:
    visit(page, viewer, "#/search?q=kind%3Asignal%20receiver%3AEX-Sig")
    settled(page)
    expect(page.locator("#view .rows [data-key]")).to_have_count(3)
    collapse = page.get_by_role("checkbox", name="Collapse repeated bursts", exact=True)
    expect(collapse).to_be_visible()
    collapse.check()
    settled(page)
    expect(page.locator("#view .rows [data-key]")).to_have_count(3)
    expect(page.locator("#view .rows > li.burst-group")).to_have_count(0)


def _check_shortcut(page: Page, viewer: Viewer, uid: str, mesh: list[str]) -> None:
    hop1, hop2, _hop4 = mesh
    requests: list[str] = []
    visit(page, viewer, f"#/search?item={hop2}&rec={uid}")
    panel = page.locator("#panel")
    button = panel.get_by_role("button", name="Compare with previous", exact=True)
    expect(button).to_be_visible()
    page.on(
        "request",
        lambda request: (
            requests.append(urlsplit(request.url).path) if "/api/v1/items/" in request.url else None
        ),
    )
    button.click()
    expect(
        page.get_by_role("navigation", name="Compare views").get_by_role("link", name="Packet diff")
    ).to_have_attribute("aria-current", "page")
    expect(page.locator('[data-delta="time"] dd')).to_have_text("+1.2 s")
    assert f"/api/v1/items/{hop1}" in requests and f"/api/v1/items/{hop2}" in requests, requests


def _check_sequence(page: Page, viewer: Viewer, uid: str, mesh: list[str]) -> None:
    hop1, hop2, _hop4 = mesh
    visit(page, viewer, f"#/search?item={hop1}&rec={uid}")
    panel = page.locator("#panel")
    expect(panel.get_by_role("heading", name="Related sequence")).to_be_visible()
    expect(panel).to_contain_text("Packet ID 7")
    sequence = panel.get_by_role("list", name="Related sequence")
    items = sequence.locator(".sequence-item")
    expect(items).to_have_count(3)
    text = items.all_inner_texts()
    assert "Hop 1" in text[0] and "Hop 2" in text[1] and "Hop 4" in text[2], text
    expect(sequence.locator(".sequence-gap")).to_contain_text("Missing hop 3")
    expect(panel.get_by_text("This item", exact=True)).to_be_visible()
    items.nth(1).get_by_role("button").click()
    expect(page).to_have_url(re.compile(re.escape(hop2)))


def _check_bursts(page: Page, viewer: Viewer, uid: str, burst: list[str]) -> None:
    visit(page, viewer, "#/packets?type=lora&sort=oldest")
    expect(page.get_by_text("4 packets", exact=True)).to_be_visible()
    toggle = page.get_by_role("checkbox", name="Collapse repeated bursts", exact=True)
    expect(toggle).to_be_visible()
    toggle.check()
    expect(page.get_by_text("\u00d73", exact=True)).to_be_visible()
    expect(page.get_by_text("Best SNR 21 dB", exact=True)).to_be_visible()
    expect(page.get_by_text("+1.0 s", exact=True)).to_be_visible()
    details = page.locator("tr.burst-group details.burst")
    expect(details.locator("table.burst-children")).to_be_hidden()
    details.locator("summary").click()
    children = details.locator("table.burst-children tbody tr")
    expect(children).to_have_count(3)
    expect(details.locator("table.burst-children")).to_be_visible()
    toggle.uncheck()
    expect(page.get_by_text("\u00d73", exact=True)).to_have_count(0)

    visit(page, viewer, "#/search?q=Example%20burst")
    settled(page)
    expect(page.locator("#view .rows [data-key]")).to_have_count(4)
    collapse = page.get_by_role("checkbox", name="Collapse repeated bursts", exact=True)
    expect(collapse).to_be_visible()
    collapse.check()
    settled(page)
    expect(page.get_by_text("\u00d73", exact=True)).to_be_visible()
    expect(page.get_by_text("Best SNR 21 dB", exact=True)).to_be_visible()
    expect(page.get_by_text("+1.0 s", exact=True)).to_be_visible()
    row = page.locator("#view .rows > li.burst-group")
    expect(row).to_have_count(1)
    expect(row.locator("details.burst")).not_to_have_attribute("open", "")
    row.locator("details.burst > summary").click()
    expect(row.locator(".burst-children .row[data-key]")).to_have_count(3)
    assert len(burst) == 4


def check(page: Page, viewer: Viewer) -> None:
    uid, mesh, burst, ident_uid, ident, pos_uid, pos = _load(viewer)
    _check_diff(page, viewer, uid, mesh)
    _check_identity_diff(page, viewer, ident_uid, ident)
    _check_position_diff(page, viewer, pos_uid, pos)
    _check_unidentified_bursts(page, viewer)
    _check_shortcut(page, viewer, uid, mesh)
    _check_sequence(page, viewer, uid, mesh)
    _check_bursts(page, viewer, uid, burst)


def keyboard(page: Page, viewer: Viewer) -> None:
    uid, mesh, _burst, _ident_uid, _ident, _pos_uid, _pos = _load(viewer)
    hop1, hop2, _hop4 = mesh
    page.goto(f"{viewer.url}#/compare?key={hop1}&recording={uid}&other={hop2}&second={uid}")
    views = page.get_by_role("navigation", name="Compare views")
    expect(views.get_by_role("link", name="Packet diff")).to_have_attribute("aria-current", "page")
    changed = page.get_by_role("button", name="Changed only", exact=True)
    viewer.tab_to(page, changed)
    page.keyboard.press("Enter")
    expect(page.locator('tr[data-field="packet_id"]')).to_have_count(0)
    bench = page.get_by_role("button", name="Open pair in Bit Bench", exact=True)
    viewer.tab_to(page, bench)
    page.keyboard.press("Enter")
    bits_a = "".join(f"{byte:08b}" for byte in bytes.fromhex("aabbccdd"))
    expect(page.locator('.hex-bench textarea[aria-label="Sliced bits"]')).to_have_value(bits_a)
