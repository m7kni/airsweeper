"""Protocol cards, list summaries, device backfill and new filters in the real browser."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Page, expect

from airsweeper import listen_search, listen_store
from tests.viewer import data
from tools.viewer.check_search import count, prepare, settled, visit
from tools.viewer.run import Viewer


def _recording() -> data.Recording:
    rec = data.Recording(
        "protocol-cards", "EX-Cards", datetime(2026, 4, 1, tzinfo=UTC), data.SENSOR
    )

    def heard(mode: str, second: float, decoded: dict, parties: list[dict], **more):
        rec.heard(mode, second, decoded=decoded, parties=parties, **more)

    ramses_party = [{"scheme": "ramses2", "value": "EX-RAM", "role": "address-0"}]
    heard(
        "ramses2", 1,
        {"opcode": "02", "addresses": ["EX-RAM"], "variant": "sum-zero"},
        ramses_party,
        snr_db=14,
        measurements=[{"name": "temperature_C", "unit": "°C", "value": 21.5, "party": ramses_party[0]}],
    )  # fmt: skip
    heard(
        "ramses2", 15,
        {"opcode": "4", "addresses": ["EX-RAM-4"], "variant": "sum-zero"},
        ramses_party,
    )  # fmt: skip
    heard(
        "zwave", 2,
        {"home": "01020304", "source": 1, "destination": 5, "command_class": 0x25},
        [{"scheme": "zwave", "value": "01020304/1", "role": "sender"}],
    )  # fmt: skip
    heard(
        "e9ca", 3,
        {"subtype": "sensor_data", "counter": 3, "key_source": "default", "temperature_C": 21.5},
        [{"scheme": "bidcos", "value": "EX-BIDCOS", "role": "device"}],
        measurements=[{"name": "temperature_C", "unit": "°C", "value": 21.5}],
    )  # fmt: skip
    heard(
        "meshtastic", 4,
        {
            "type": "PHY frame", "source": "EX-MS1", "destination": "EX-MS2",
            "portnum": 3, "hop_limit": 2, "text": "Example mesh text", "frame_hex": "aabbcc",
        },
        [
            {"scheme": "meshtastic", "value": "EX-MS1", "role": "sender"},
            {"scheme": "meshtastic", "value": "EX-MS2", "role": "receiver"},
        ],
        snr_db=14,
    )  # fmt: skip
    heard(
        "meshcore", 5,
        {"source": "EX-MC1", "destination": "EX-MC2", "route_type": 1, "payload_type": 2},
        [{"scheme": "meshcore", "value": "EX-MC", "role": "sender"}],
    )  # fmt: skip
    heard(
        "ble-adv", 6,
        {"pdu_type": "ADV_IND", "adva": "EX:01", "local_name": "EX Beacon", "tx_power_dbm": -4},
        [{"scheme": "ble-addr", "value": "EX-BLE", "role": "sender"}],
    )  # fmt: skip
    heard(
        "ermes", 7,
        {
            "country_code": 99, "operator_code": 3, "paging_area": 7, "zone": 2,
            "messages": [{"local_address": 1234, "initial_address": 77, "batch": 2}],
        },
        [],
    )  # fmt: skip
    heard(
        "inmarsat-c", 8,
        {"satellite": 0, "station": 5, "variant": "bulletin", "network_version": 1},
        [{"scheme": "inmarsat-mes", "value": "EX-INM", "role": "sender"}],
    )  # fmt: skip
    heard(
        "inmarsat-aero-1200", 9, {"signal_units": 4, "variant": "aero"}, [],
    )  # fmt: skip
    heard(
        "dab", 10,
        {"eid": 1, "ensemble_label": "EX Ensemble", "service_labels": ["EX One"]},
        [],
    )  # fmt: skip
    heard(
        "rds", 11,
        {"pi": "EX01", "ps": "EX Service", "pty": 1, "station": "EX Station"},
        [],
    )  # fmt: skip
    heard("gsm", 12, {"mcc": "001", "mnc": "01", "lac": 1, "cell_id": 2}, [])
    heard(
        "ieee802154", 13,
        {"protocol": "zigbee", "network_name": "EX Net", "update_id": 4},
        [
            {"scheme": "eui64", "value": "EX-EUI", "role": "sender"},
            {"scheme": "802.15.4-short", "value": "EX-SHORT", "role": "sender"},
        ],
    )  # fmt: skip
    heard(
        "dect", 14,
        {"rfpi": "EX-RFPI", "ari_class": 2, "arc": 3},
        [{"scheme": "dect-rfpi", "value": "EX-RFPI", "role": "sender"}],
    )  # fmt: skip
    meter_party = [{"scheme": "wmbus", "value": "EX-METER", "role": "device"}]
    for second, value in ((16, 12.5), (17, 13.5)):
        heard(
            "wmbus", second,
            {"manufacturer": "EX", "medium": "water", "address": "EX-METER"},
            meter_party,
            measurements=[{"name": "volume", "unit": "L", "value": value, "party": meter_party[0]}],
        )  # fmt: skip
    return rec


def _load(viewer: Viewer) -> str:
    rec = _recording()
    with TemporaryDirectory() as folder:
        path = Path(folder) / "protocol-cards.db"
        with listen_store.run(path, {}) as (db, run):
            listen_store.insert(db, run, data.AUDIO, rec.rows, rec.source)
        listen_search.sync(viewer.pg, path)
    prepare(viewer)
    return rec.source["uid"][:32]


def _key(viewer: Viewer, uid: str, mode: str) -> str:
    [(key,)] = viewer.pg.execute(
        """SELECT e.event_key FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
        JOIN radio.protocol p ON p.id=e.protocol_id WHERE r.uid=%s AND p.name=%s
        ORDER BY e.t LIMIT 1""",
        (uid, mode),
    ).fetchall()
    return key


def _open_panel(page: Page, viewer: Viewer, key: str, uid: str) -> None:
    visit(page, viewer, f"#/search?item={key}&rec={uid}")
    expect(page.locator("#panel").get_by_role("region", name="Protocol summary")).to_be_visible()


def check(page: Page, viewer: Viewer) -> None:
    uid = _load(viewer)

    # Packets list rows carry protocol-aware summaries and accept the new filters.
    visit(page, viewer, "#/packets?type=meshtastic")
    table = page.get_by_role("table", name="Packets")
    expect(table).to_contain_text("From: EX-MS1")
    expect(table).to_contain_text("To: EX-MS2")
    expect(table).to_contain_text("Text: Example mesh text")
    form = page.get_by_role("search", name="Filter packets")
    form.get_by_label("Words", exact=True).fill("Example mesh")
    form.get_by_role("button", name="Filter packets").click()
    expect(page.get_by_text("1 packet", exact=True)).to_be_visible()
    form.get_by_label("Words", exact=True).fill("")
    form.get_by_label("Minimum SNR (dB)", exact=True).fill("13")
    form.get_by_role("button", name="Filter packets").click()
    expect(page.get_by_text("1 packet", exact=True)).to_be_visible()
    form.get_by_label("Identity", exact=True).fill("EX-MS1")
    form.get_by_role("button", name="Filter packets").click()
    expect(page.get_by_text("1 packet", exact=True)).to_be_visible()
    visit(page, viewer, "#/packets?field.opcode=02")
    expect(form.get_by_label("Field opcode", exact=True)).to_have_value("02")
    expect(page.get_by_text("1 packet", exact=True)).to_be_visible()
    expect(table).to_contain_text("Opcode: 02")

    # Equality in the decoder field encodes as field.opcode=4, not field.opcode==4.
    with page.expect_response(lambda reply: urlsplit(reply.url).path == "/api/v1/packets"):
        visit(page, viewer, "#/packets?type=ramses2")
    expect(page.get_by_text("2 packets", exact=True)).to_be_visible()
    form = page.get_by_role("search", name="Filter packets")
    form.locator('input[name="field"]').fill("opcode=4")
    with page.expect_response(lambda reply: urlsplit(reply.url).path == "/api/v1/packets") as asked:
        form.get_by_role("button", name="Filter packets").click()
    params = parse_qs(urlsplit(asked.value.url).query)
    assert params.get("field.opcode") == ["4"]
    assert asked.value.status == 200 and "bad_filter" not in asked.value.text()
    expect(page.get_by_text("1 packet", exact=True)).to_be_visible()

    # Protocol cards and formatted reading tiles in the detail panel.
    ramses = _key(viewer, uid, "ramses2")
    _open_panel(page, viewer, ramses, uid)
    panel = page.locator("#panel")
    expect(panel.get_by_role("region", name="Protocol summary")).to_contain_text("Opcode")
    expect(panel.get_by_role("region", name="Protocol summary")).to_contain_text("02")
    readings = panel.get_by_role("list", name="Readings")
    expect(readings).to_contain_text("Temperature C")
    expect(readings).to_contain_text("21.5 °C")
    expect(panel.get_by_role("link", name="Open device chart")).to_be_visible()
    meter = _key(viewer, uid, "wmbus")
    _open_panel(page, viewer, meter, uid)
    expect(panel.get_by_role("list", name="Readings")).to_contain_text("Volume")
    chart = panel.get_by_role("link", name="Open device chart")
    expect(chart).to_be_visible()
    with page.expect_response(lambda reply: "/api/v1/devices?" in reply.url) as asked:
        chart.click()
    params = parse_qs(urlsplit(asked.value.url).query)
    assert params.get("tab") == ["meters"], "Meter chart link did not select the meters tab"
    assert params.get("device") == ["wmbus::EX-METER"]
    expect(page.get_by_role("figure", name="volume (L)", exact=True)).to_be_visible()
    expect(page.get_by_text("No sensors matched")).to_have_count(0)
    for mode, expected in (
        ("zwave", "Command class"),
        ("e9ca", "Subtype"),
        ("meshtastic", "Portnum"),
        ("meshcore", "Route type"),
        ("ble-adv", "PDU type"),
        ("ermes", "Country code"),
        ("inmarsat-c", "Satellite"),
        ("inmarsat-aero-1200", "Signal units"),
        ("dab", "Eid"),
        ("rds", "Pi"),
        ("gsm", "MCC"),
    ):
        _open_panel(page, viewer, _key(viewer, uid, mode), uid)
        expect(panel.get_by_role("region", name="Protocol summary")).to_contain_text(expected)
        if mode == "inmarsat-c":
            expect(panel).to_contain_text("Inmarsat messaging")

    # Messages lists include ERMES pages and the newly unlocked report protocols.
    visit(page, viewer, "#/messages?tab=pages&recording=" + uid)
    expect(page.get_by_role("table", name="Pages without text")).to_contain_text("ERMES")
    visit(page, viewer, "#/messages?tab=reports&recording=" + uid)
    reports = page.get_by_role("table", name="Protocol reports")
    for _mode, text in (
        ("inmarsat-c", "Network version: 1"),
        ("dab", "Ensemble: 1"),
        ("gsm", "MCC: 001"),
        ("ble-adv", "PDU: ADV_IND"),
        ("ramses2", "Opcode: 02"),
        ("e9ca", "Subtype: sensor_data"),
    ):
        expect(reports).to_contain_text(text)
    expect(reports).to_contain_text("Inmarsat")

    # Device directory includes the new sensor protocols and names every scheme.
    visit(page, viewer, "#/devices")
    for value in ("EX-BLE", "EX-MC", "EX-EUI", "EX-SHORT", "EX-RFPI"):
        expect(page.get_by_role("link", name=re.compile(value))).to_be_visible()

    # Search filters and completion advertise the new fields and numeric operators.
    visit(page, viewer, "#/search?q=kind:frame%20type:ramses2%20reading.temperature_C%3E%3D20")
    settled(page)
    expect(count(page)).to_have_text("1 item")
    visit(page, viewer, "#/search?q=type:meshtastic%20has:raw")
    settled(page)
    expect(count(page)).to_have_text("1 item")
    visit(page, viewer, "#/search?q=kind:frame%20type:ramses2%20has:readings")
    settled(page)
    expect(count(page)).to_have_text("1 item")
    visit(page, viewer)
    box = page.get_by_role("combobox", name="Search", exact=True)
    box.focus()
    page.keyboard.type("type:ramses2 field.opc")
    expect(page.get_by_role("option", name=re.compile(r"^field\.opcode="))).to_be_visible()
    box.fill("type:ramses2 field.temperature_C>")
    expect(page.get_by_role("option", name=re.compile(r"^field\.temperature_C>="))).to_be_visible()


def keyboard(page: Page, viewer: Viewer) -> None:
    uid = _load(viewer)
    ramses = _key(viewer, uid, "ramses2")
    _open_panel(page, viewer, ramses, uid)
    panel = page.locator("#panel")
    expect(panel.get_by_role("region", name="Protocol summary")).to_contain_text("Opcode")
    visit(page, viewer, "#/search?q=kind:frame%20type:ramses2%20reading.temperature_C%3E%3D20")
    settled(page)
    expect(count(page)).to_have_text("1 item")
    visit(page, viewer)
    box = page.get_by_role("combobox", name="Search", exact=True)
    viewer.tab_to(page, box)
    page.keyboard.type("type:ramses2 field.temperature_C>")
    expect(page.get_by_role("option", name=re.compile(r"^field\.temperature_C>="))).to_be_visible()
