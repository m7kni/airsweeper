"""Read saved identity names and the exact search values in a real item panel."""

from __future__ import annotations

from playwright.sync_api import Page, expect

from airsweeper.viewer.ids import Identity
from tools.viewer.check_edits import activate, shot
from tools.viewer.check_search import prepare, visit
from tools.viewer.run import Viewer

EDITS = True
# The schemes the readers write, with one invented model for the rtl433 family.
KINDS = [
    "dmr-radio",
    "dmr-group",
    "dpmr-radio",
    "edacs-group",
    "edacs-radio",
    "idas-group",
    "idas-radio",
    "idas-site",
    "mpt-radio",
    "mpt-group",
    "nxdn-radio",
    "nxdn-group",
    "nxdn48-radio",
    "nxdn48-group",
    "nxdn96-radio",
    "nxdn96-group",
    "p25-group",
    "p25-radio",
    "p25-system",
    "smartnet-group",
    "smartnet-radio",
    "tetra-group",
    "tetra-network",
    "tetra-ssi",
    "tetra-tsi",
    "ysf-group",
    "ysf-radio",
    "802.15.4-short",
    "aprs",
    "beacon-406",
    "beacon-406-sgb",
    "callsign",
    "enocean",
    "eui64",
    "flex",
    "icao24",
    "ip",
    "knx-group",
    "knx-individual",
    "knx-serial-or-domain",
    "lj1200-address",
    "lj1200-site",
    "lorawan",
    "lorawan-netid",
    "meshtastic",
    "mmsi",
    "nav-ident",
    "pocsag",
    "ramses2",
    "rtl433/EX-Dual",
    "sigfox",
    "sonde",
    "wmbus",
    "zwave",
    "channel",
]


def exercise(page: Page, viewer: Viewer, keys: bool) -> None:
    prepare(viewer)
    press = activate(page, viewer, keys, most=400)
    with viewer.pg.transaction():
        for i, scheme in enumerate(KINDS):
            channel = scheme == "channel"
            who = Identity(scheme, "451000000" if channel else f"EX-{i}", "dmr" if channel else "")
            viewer.pg.execute(
                "INSERT INTO viewer.edit(kind,subject,source,value) VALUES('name',%s,'owner',to_jsonb(%s::text))",
                (str(who), f"Example {i:02}"),
            )
    visit(page, viewer, "#/tags?tab=names")
    table = page.get_by_role("table", name="Names")
    rows = table.locator("tbody tr")
    expect(rows).to_have_count(len(KINDS))
    shot(page, viewer, "kinds", keys)
    for scheme, label in zip(KINDS, rows.locator("td:nth-child(3)").all_inner_texts(), strict=True):
        assert label and scheme not in label, (scheme, label)
    first = rows.first
    expect(first).to_contain_text("DMR radio")
    press(first.locator("summary", has_text="Technical detail"))
    expect(first.get_by_text("dmr-radio::EX-0", exact=True)).to_be_visible()
    press(first.get_by_role("button", name="Rename EX-0 on DMR radio"))
    expect(page.get_by_role("dialog", name="Name EX-0 on DMR radio")).to_be_visible()
    shot(page, viewer, "rename", keys)

    [(key,)] = viewer.pg.execute(
        "SELECT event_key FROM event JOIN call ON id=event_id WHERE status='ok' LIMIT 1"
    ).fetchall()
    visit(page, viewer, f"#/calls?item={key}")
    panel = page.locator("#panel")
    expect(panel.get_by_text("Status", exact=True)).to_be_visible()
    expect(panel.get_by_text("Status", exact=True).locator("..").locator("dd")).to_contain_text(
        "Decoded"
    )
    assert "dmr-radio" not in panel.inner_text()
    shot(page, viewer, "call", keys)
    press(panel.locator("summary", has_text="Technical detail").first)
    expect(panel.get_by_text("ok", exact=True).first).to_be_visible()


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, True)
