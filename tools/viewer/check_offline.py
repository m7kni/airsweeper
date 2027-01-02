"""Browse every screen with neither the live service nor any file folders configured.

check_export covers downloads with a private output folder but no media share.
Here even that folder is absent, and the viewer only has read access.
"""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import Page, expect

from tests.viewer.data import devices, pictures
from tools.viewer.check_devices import SPARSE
from tools.viewer.check_edits import activate
from tools.viewer.check_recordings import HOME, NIGHT
from tools.viewer.check_search import count, prepare, rows, settled, shown, stored, visit
from tools.viewer.run import Viewer


def signals(page: Page, viewer: Viewer, keys: bool, fixture: pictures.Fixture) -> None:
    # Only image requests for these known missing files should return Unavailable.
    viewer.expected.update(f"503 for {fixture.url(version)}/image" for version in pictures.GOOD)
    rec = fixture.recording
    choice = f"recording={rec}&key={fixture.keys['1.1']}"
    visit(page, viewer, f"#/pictures?{choice}")
    selected = page.get_by_role("figure", name="Selected run")
    expect(selected.get_by_text("Picture unavailable.", exact=False)).to_be_visible()
    expect(selected).to_contain_text("30 checked frames")
    activate(page, viewer, keys)(selected.get_by_role("link", name="Open recording"))
    expect(page.get_by_role("table", name="Visible items")).to_contain_text("10 s")
    expect(page.get_by_text("No clip storage is set up.", exact=False)).to_be_visible()
    expect(page.get_by_label("Averaging")).to_be_disabled()

    pair = f"{choice}&second={rec}&other={fixture.keys['2.0']}"
    for route in (f"#/measure?{choice}", f"#/compare?{pair}"):
        visit(page, viewer, route)
        if route.startswith("#/compare"):
            activate(page, viewer, keys)(page.get_by_role("link", name="Signal compare"))
        expect(page.get_by_text("Measuring needs a retained raw clip", exact=False)).to_be_visible()
        expect(page.get_by_role("link", name="Open workbench")).to_have_attribute(
            "href", "#/workbench"
        )


def data_tabs(page: Page, viewer: Viewer, keys: bool) -> None:
    press = activate(page, viewer, keys)
    visit(page, viewer, "#/messages?type=pocsag")
    settled(page)
    expect(count(page)).to_have_text("330 items")
    tabs = page.get_by_role("navigation", name="Kind of data")
    press(tabs.get_by_role("link", name="Sensors"))
    expect(page.get_by_role("link", name=SPARSE, exact=True)).to_be_visible()
    press(tabs.get_by_role("link", name="Meters"))
    expect(page.get_by_text("12 receptions, 0 readings", exact=True)).to_be_visible()
    press(tabs.get_by_role("link", name="Packets"))
    expect(page.get_by_role("row").filter(has_text="EX06")).to_contain_text("EX07")


def browse(page: Page, viewer: Viewer, keys: bool) -> None:
    visit(page, viewer, HOME)
    expect(
        page.get_by_text("The audio files of 1 recording could not be checked", exact=False)
    ).to_be_visible()
    activate(page, viewer, keys)(page.get_by_role("link", name="Open Following"))
    expect(page.get_by_role("link", name="EX-101", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="Queue unheard calls")).to_be_disabled()
    visit(page, viewer, f"#/recordings?{NIGHT}")
    expect(page.get_by_role("table", name="Recordings", exact=True)).to_contain_text(
        "EX-Receiver-2"
    )
    visit(page, viewer, "#/live")
    expect(page.get_by_text("No live radio service is set up.")).to_be_visible()
    expect(page.get_by_role("link", name="Search saved items")).to_have_attribute(
        "href", "#/search"
    )
    visit(page, viewer, "#/coverage")
    expect(page.get_by_role("table", name="Exact and fuzzy search")).to_be_visible()
    expect(page.get_by_role("button", name="Send batch for indexing")).to_be_disabled()
    visit(page, viewer, "#/identity?id=dmr-radio::EX-101")
    settled(page)
    expect(count(page)).to_have_text("8 items")
    visit(page, viewer, "#/trunked")
    expect(page.get_by_role("link", name="Frames 159")).to_be_visible()
    visit(page, viewer, "#/map")
    expect(page.get_by_text("12 positions on this page")).to_be_visible()
    visit(page, viewer, "#/unknown")
    expect(
        page.get_by_role("listitem").filter(has_text="Symbols/s1200").get_by_role("link")
    ).to_be_visible()
    visit(page, viewer, "#/analysis?from=2025-10-25T22:00Z&to=2025-10-26T02:00Z&type=pocsag")
    hours = page.get_by_role("table", name="Hour").first
    for zone in ("BST", "GMT"):
        expect(hours.get_by_role("link", name=f"01:00 {zone}")).to_be_visible()
    visit(page, viewer, "#/unusual?date=2025-10-25")
    expect(page.get_by_text("not enough matching coverage", exact=False)).to_be_visible()


def exercise(page: Page, viewer: Viewer, keys: bool) -> None:
    with TemporaryDirectory() as folder:
        devices.fill(viewer.pg, Path(folder))
        fixture = pictures.load(viewer.pg, Path(folder))
    prepare(viewer)
    # A saved follow predates the loss of the share. The viewer itself stays read-only.
    viewer.pg.execute("""INSERT INTO viewer.follow(id,name,filters,revision)
        VALUES (gen_random_uuid(),'Example group',
            '{"identities":[{"id":"dmr-group::EX-TG8"}]}',gen_random_uuid())""")
    browse(page, viewer, keys)
    data_tabs(page, viewer, keys)
    signals(page, viewer, keys, fixture)
    press = activate(page, viewer, keys)
    visit(page, viewer, "#/tags")
    expect(page.get_by_text("No tags yet", exact=True)).to_be_visible()
    press(page.get_by_role("link", name="Automatic rules"))
    expect(page.get_by_text("No automatic rules yet", exact=True)).to_be_visible()
    expect(page.get_by_text("Editing is not set up.")).to_be_visible()
    assert page.evaluate("fetch('/api/v1/health').then(r => r.json())")["files"] == {}

    # A file was stored for these calls. Losing the share must not lose the calls.
    since = "2025-10-25T23:50Z"
    wanted = stored(
        viewer, "e.t >= %s AND e.id IN (SELECT event_id FROM call WHERE mp3 IS NOT NULL)", since
    )
    assert wanted
    for route in ("#/search?kind=call", "#/calls?tab=calls"):
        visit(page, viewer, f"{route}&has=audio&from={since}")
        settled(page)
        expect(count(page)).to_have_text(f"{len(wanted)} items")
        assert shown(page) == wanted

    press(rows(page).first)
    panel = page.locator("#panel")
    expect(panel).to_contain_text("EX-TG7")
    # Tabbing through the detail pane must not scroll the list behind the page header.
    results_top = page.evaluate("scrollY")
    press(panel.locator("summary", has_text="Stored data"))
    assert page.evaluate("scrollY") == results_top, "Opening Stored data scrolled the results"
    expect(
        panel.get_by_text("No folder is set for the place where this file was stored.")
    ).to_be_visible()
    expect(panel.get_by_role("link", name="Open the audio")).to_have_count(0)
    for label in ("Raw samples", "Stored spectrum"):
        part = panel.locator("dl > div", has=page.get_by_text(label, exact=True))
        expect(part).to_contain_text("No folder for clips and spectrums")

    # Test the actual hit target after opening details. A click would scroll it first.
    radio = page.get_by_role("button", name="Set the radio", exact=True)
    assert radio.evaluate("""button => {
        const {left, top, width, height} = button.getBoundingClientRect();
        return button.contains(document.elementFromPoint(left + width / 2, top + height / 2));
    }"""), "The Radio filter button is obscured after opening Stored data"

    # As a checkbox scrolls under the toolbar, the centre of its exposed part can
    # approach the toolbar edge. A 24px disc there must not hit another action.
    assert page.locator(".results .pick input").first.evaluate("""box => {
        const {left, width} = box.getBoundingClientRect();
        const x = left + width / 2;
        const bar = document.querySelector('.results .rbar');
        const y = bar.getBoundingClientRect().bottom;
        return [...bar.querySelectorAll('button, a[href], input')].every(action => {
            const r = action.getBoundingClientRect();
            return Math.hypot(Math.max(r.left - x, x - r.right, 0), y - r.bottom) >= 12;
        });
    }"""), "A toolbar action crowds the selection column as results scroll"


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, True)
