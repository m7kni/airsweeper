"""The sweep through Chromium and the real viewer, with invented results."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import Page, expect

from airsweeper.config import Config
from airsweeper.storage import Folder
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement
from airsweeper.viewer.import_sweep import import_sweep
from airsweeper.web.app import create_app
from tests.helpers import record
from tests.viewer.data.sweep import PAGER, SNAPSHOT, fill
from tests.viewer.test_app import _serving
from tests.viewer.test_survey_faults import scene
from tools.viewer.check_player import until
from tools.viewer.check_search import prepare, settled, shown, stored, visit
from tools.viewer.run import Viewer


def begin(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    visit(page, viewer, "#/sweep")
    expect(page.get_by_role("heading", name="Sweep history", level=1)).to_be_visible()
    expect(page.get_by_text("No sweep has been imported.", exact=False)).to_be_visible()
    fill(viewer.pg)
    page.reload()
    expect(page.get_by_role("table", name="Signals found")).to_contain_text("EX mesh")


def missing_band(page: Page, viewer: Viewer, *, keyboard_only: bool = False) -> None:
    # A gap can be a missing row, not just a saved row whose bins are all null.
    viewer.pg.execute(
        "DELETE FROM viewer_derived.sweep_cell WHERE sweep=%s AND cell=1", (SNAPSHOT,)
    )
    visit(page, viewer, "#/sweep?cell=0" if keyboard_only else "#/sweep")
    found = page.get_by_role("table", name="Signals found")
    expect(found).to_contain_text("EX mesh")
    zoom = page.get_by_label("Zoom to band")

    def in_gap() -> None:
        until(
            page,
            """() => document.querySelector('.sweep .state.error') ||
            document.querySelector('.sweep')?.textContent.includes('No signals match.')""",
        )
        error = page.locator(".sweep .state.error p")
        assert not error.is_visible(), error.inner_text()
        expect(zoom).to_have_value("1")
        expect(page.get_by_text("No trace was saved for this band.")).to_be_visible()
        expect(page.get_by_role("button", name="Whole sweep")).to_be_visible()

    if keyboard_only:
        viewer.tab_to(page, zoom)
        page.keyboard.press("ArrowDown")
        in_gap()
    else:
        page.get_by_role("button", name="152.000 MHz to 156.000 MHz", exact=False).click()
        in_gap()
        page.get_by_role("button", name="Whole sweep").click()
        expect(found).to_contain_text("EX mesh")
        chart = page.get_by_role("img", name="Strongest level", exact=False)
        bounds = chart.bounding_box()
        assert bounds
        chart.click(position={"x": bounds["width"] / 2, "y": 10})
        in_gap()
    page.reload()
    in_gap()


def check(page: Page, viewer: Viewer) -> None:
    begin(page, viewer)
    page.get_by_role("combobox", name="Scan", exact=True).select_option("compare")
    page.get_by_role("button", name="Apply").click()
    expect(page.get_by_role("table", name="Sensitive scan")).to_contain_text("EX pager repeat")
    expect(page.get_by_role("table", name="Main scan")).not_to_contain_text("EX pager repeat")
    other = page.get_by_role("table", name="Sensitive scan")
    heading = other.get_by_role("columnheader").first.get_by_role("link")
    heading.click()
    expect(heading).to_contain_text("↑")
    expect(heading).to_be_focused()
    page.keyboard.press("Enter")
    expect(heading).to_contain_text("↓")
    expect(heading).to_be_focused()
    page.get_by_role("link", name="Clear", exact=True).click()
    chart = page.get_by_role("img", name="Strongest level", exact=False)
    bounds = chart.bounding_box()
    assert bounds
    # The first cell has a continuous trace. Only the middle cell is a gap.
    chart.hover(position={"x": bounds["width"] * 0.1, "y": 10})
    expect(page.locator("output")).to_contain_text("4.0 dB")
    chart.hover(position={"x": bounds["width"] * 0.5, "y": 10})
    expect(page.locator("output")).to_contain_text("No trace")
    chart.click(position={"x": 10, "y": 10})
    expect(page.get_by_label("Zoom to band")).to_have_value("0")
    page.get_by_role("button", name="History of EX pager at 150.000 MHz").click()
    expect(page.get_by_role("table", name="Visits when heard")).to_contain_text("11.0 dB")
    page.get_by_role("button", name="Show observations").click()
    page.get_by_text("EX pager · measured (disputed)", exact=False).click()
    expect(page.get_by_text("Rival names: EX pulse")).to_be_visible()
    expect(page.get_by_role("table", name="Detector readings")).to_contain_text("0.70")
    if folder := os.getenv("SWEEP_SHOTS"):
        page.screenshot(path=Path(folder) / f"observations-{viewer.theme}.png")
    expect(page.get_by_role("table", name="Individual events")).to_contain_text("pocsag")
    page.get_by_role("button", name="150.025 MHz · EX mesh", exact=False).click()
    expect(page.get_by_role("dialog")).to_contain_text("Pulse shape")
    page.get_by_role("button", name="Close", exact=True).click()
    page.get_by_role("button", name="Whole sweep").click()
    page.get_by_role("link", name="Radio comparison").click()
    expect(page.get_by_role("table", name="Receiver differences")).to_contain_text("-2.5 dB")
    page.get_by_label("First radio").select_option("EX-B")
    expect(
        page.get_by_role("table", name="Receiver differences").get_by_role(
            "cell", name="2.5 dB", exact=True
        )
    ).to_be_visible()
    page.get_by_role("link", name="Plan", exact=True).click()
    expect(page.get_by_role("table", name="Sweep plan")).to_contain_text("0 / 2")
    page.get_by_role("link", name="New finds").click()
    expect(page.get_by_role("heading", name="3 dated finds")).to_be_visible()
    page.get_by_label("Exact frequency in MHz").fill("150")
    page.get_by_role("button", name="Look up").click()
    expect(page.get_by_role("table", name="Signals found")).not_to_contain_text("EX mesh")
    expect(page.get_by_role("table", name="Individual events")).to_contain_text("passed")
    page.get_by_role("link", name="Open in Search", exact=True).click()
    expect(page.get_by_label("From, in MHz")).to_have_value("150")
    expect(page.get_by_label("Below, in MHz")).to_have_value("150")
    assert page.evaluate("document.body.scrollWidth <= innerWidth")

    # A channel with both calls and routine frames must keep both in Search.
    visit(page, viewer, "#/sweep")
    page.get_by_label("Exact frequency in MHz").fill("450.025")
    page.get_by_role("button", name="Look up").click()
    expect(page.get_by_role("table", name="Individual events")).to_contain_text("frame")
    page.get_by_role("link", name="Open in Search", exact=True).click()
    settled(page)
    assert shown(page) == stored(viewer, "e.freq_hz=450025000")
    missing_band(page, viewer)
    detector_outcomes(page, viewer)


def detector_outcomes(page: Page, viewer: Viewer) -> None:
    """Check the same faults, disabled detector and skipped count on both pages."""
    with TemporaryDirectory() as scratch:
        folder = Folder(Path(scratch))
        folder.make()
        carrier = Placement(generators()["carrier"], 433_200_000, 25)
        record(folder.recordings, [carrier], 2)[1].close()
        scene(folder)
        with _serving(create_app(folder, Config())) as port:
            browser = page.context.browser
            assert browser
            with browser.new_page(color_scheme=viewer.theme) as old:
                old.goto(f"http://127.0.0.1:{port}/#/recordings/1")
                expect(old.get_by_text("Detectors that failed")).to_be_visible()
                facts = old.locator("dl > div")
                failures = facts.filter(has_text="Detectors that failed").locator("dd")
                expect(failures).to_contain_text("ofdm:")
                expect(failures).to_contain_text("pocsag: TimeoutError")
                expect(facts.filter(has_text="Detectors turned off").locator("dd")).to_contain_text(
                    "flex"
                )
                skipped = facts.filter(has_text="Not examined").locator("dd").inner_text()
                assert skipped == "3"
        snapshot = import_sweep(viewer.pg, folder)
    visit(page, viewer, f"#/sweep?snapshot={snapshot}")
    page.get_by_role("link", name="Detector outcomes").click()
    table = page.get_by_role("table", name="Detector outcomes")
    for detector, result in (
        ("ofdm", "failed"),
        ("pocsag", "timeout"),
        ("flex", "disabled"),
        ("carrier", "ran"),
    ):
        expect(table.get_by_role("row").filter(has_text=detector).first).to_contain_text(result)
    expect(page.get_by_text(f"Candidates not examined: {skipped}", exact=False)).to_be_visible()
    assert "private-marker" not in page.locator("body").inner_text()
    page.get_by_role("link", name="Next slice").click()
    expect(table.get_by_role("row").filter(has_text="pocsag")).to_contain_text("not examined")
    page.get_by_label("Slice number").fill("1")
    page.get_by_role("button", name="Go to slice").click()
    expect(table).to_contain_text("timeout")
    until(page, "() => document.body.scrollWidth <= innerWidth")


def keyboard(page: Page, viewer: Viewer) -> None:
    begin(page, viewer)
    # Add a second page of both visits and observations for the same invented signal.
    viewer.pg.execute(
        """INSERT INTO viewer_derived.sweep_hearing(sweep,signal,visit,at,radio,stage,seconds,hz)
        SELECT sweep,signal,n,at-interval '1 day','EX later page',stage,seconds,hz
        FROM viewer_derived.sweep_hearing CROSS JOIN generate_series(3,51) AS n
        WHERE sweep=%s AND signal=%s AND visit=2""",
        (SNAPSHOT, PAGER),
    )
    viewer.pg.execute(
        """INSERT INTO viewer_derived.sweep_observation
        SELECT sweep,n,recording,signal,hz,inside,jsonb_set(detail,'{rivals}','[]')
        FROM viewer_derived.sweep_observation CROSS JOIN generate_series(2,51) AS n
        WHERE sweep=%s AND signal=%s AND observation=1""",
        (SNAPSHOT, PAGER),
    )
    zoom = page.get_by_label("Zoom to band")
    viewer.tab_to(page, zoom)
    page.keyboard.press("ArrowDown")
    expect(zoom).to_have_value("0")
    expect(page.get_by_role("button", name="Whole sweep")).to_be_visible()
    viewer.tab_to(page, zoom)
    page.keyboard.press("Shift+Tab")
    reading = page.locator(".sweep-spectrum output")
    assert "148.000 MHz to 148.03125 MHz" in reading.inner_text(), "Tab skipped the first bin"
    page.keyboard.press("End")
    expect(reading).to_have_text("151.96875 MHz to 152.000 MHz · 3.0 dB · 0 signals")
    history = page.get_by_role("button", name="History of EX pager at 150.000 MHz")
    expect(history).to_be_visible()
    viewer.tab_to(page, history)
    page.keyboard.press("Enter")
    dialog = page.get_by_role("dialog", name="Signal history")
    visits = dialog.get_by_role("table", name="Visits when heard")
    expect(visits).to_contain_text("EX-A")
    viewer.tab_to(page, dialog.get_by_role("button", name="Show observations"))
    page.keyboard.press("Enter")
    disputed = dialog.get_by_text("EX pager · measured (disputed)", exact=False)
    expect(disputed).to_have_count(50)
    expect(disputed.first, "Show observations must focus the first new reading").to_be_focused()
    page.keyboard.press("Enter")
    expect(page.get_by_text("Rival names: EX pulse")).to_be_visible()
    more = dialog.get_by_role("button", name="More observations")
    viewer.tab_to(page, more)
    page.keyboard.press("Space")
    expect(more).to_have_count(0)
    expect(disputed).to_have_count(51)
    expect(disputed.last, "The last observation page must focus its new reading").to_be_focused()

    ask = dialog.get_by_role("button", name="Check Ofcom register")
    viewer.tab_to(page, ask)
    page.keyboard.press("Enter")
    status = dialog.get_by_role("status")
    register = status.filter(has_text="A licence does not identify a signal.").or_(
        status.filter(has_text="No register available.")
    )
    expect(register, "The register lookup must focus its result").to_be_focused()

    next_page = dialog.get_by_role("button", name="Next 50")
    previous = dialog.get_by_role("button", name="Previous 50")
    viewer.tab_to(page, next_page)
    page.keyboard.press("Enter")
    expect(visits.get_by_role("row")).to_have_count(2)
    expect(previous, "The last visit page must focus the surviving pager").to_be_focused()
    page.keyboard.press("Enter")
    expect(visits.get_by_role("row")).to_have_count(51)
    expect(next_page, "The first visit page must focus the surviving pager").to_be_focused()

    neighbour = dialog.get_by_role("button", name="150.025 MHz · EX mesh", exact=False)
    viewer.tab_to(page, neighbour)
    page.keyboard.press("Space")
    heading = dialog.get_by_role("heading", name="150.025 MHz · EX mesh", exact=True)
    expect(heading, "Neighbour navigation must focus the new signal heading").to_be_focused()
    viewer.tab_to(page, dialog.get_by_role("button", name="Show observations"))
    page.keyboard.press("Enter")
    expect(dialog.locator(":focus"), "Empty observations must focus the result").to_have_text(
        "No individual readings were saved."
    )
    page.keyboard.press("Escape")
    expect(history).to_be_focused()
    viewer.tab_to(page, page.get_by_role("link", name="EX pager", exact=True))
    page.keyboard.press("Enter")
    expect(page.get_by_role("table", name="Signals found")).to_contain_text("EX pager")
    expect(page.get_by_role("table", name="Signals found")).not_to_contain_text("EX mesh")
    query = page.get_by_label("Type, method, band or MHz")
    viewer.tab_to(page, query)
    page.keyboard.type("EX")
    page.keyboard.press("Enter")
    expect(page.get_by_role("link", name="Clear type · EX pager")).to_be_visible()
    expect(page.get_by_role("table", name="Signals found")).not_to_contain_text("EX mesh")
    page.reload()
    expect(query).to_have_value("EX")
    expect(page.get_by_role("link", name="Clear type · EX pager")).to_be_visible()
    page.go_back()
    page.go_back()
    expect(page.get_by_role("table", name="Signals found")).to_contain_text("EX mesh")
    page.keyboard.press("Home")
    expect(page.get_by_role("heading", level=1)).to_be_in_viewport(ratio=1)

    visit(page, viewer, "#/sweep")
    viewer.tab_to(page, page.get_by_label("Exact frequency in MHz"))
    page.keyboard.type("450.025")
    page.keyboard.press("Enter")
    expect(page.get_by_role("table", name="Individual events")).to_contain_text("frame")
    # Reach the channel from the lookup before the band controls and sortable columns.
    channel = page.get_by_role("link", name="Search 450.025 MHz")
    expect(channel).to_be_visible()
    viewer.tab_to(page, channel, most=3)
    page.keyboard.press("Enter")
    settled(page)
    assert shown(page) == stored(viewer, "e.freq_hz=450025000")
    missing_band(page, viewer, keyboard_only=True)

    visit(page, viewer, "#/sweep")
    expect(zoom).to_be_visible()
    bins = page.get_by_role("slider", name="Trace bin")
    viewer.tab_to(page, bins)
    page.keyboard.press("ArrowLeft")
    expect(reading).to_have_text("148.000 MHz to 148.03125 MHz · 4.0 dB · 0 signals")
    page.keyboard.press("End")
    page.keyboard.press("ArrowRight")
    expect(reading).to_have_text("159.96875 MHz to 160.000 MHz · 6.0 dB · 0 signals")
    page.keyboard.press("Home")
    for _ in range(128):
        page.keyboard.press("ArrowRight")
    expect(reading).to_have_text("152.000 MHz to 152.03125 MHz · No trace · 0 signals")
    for _ in range(64):
        page.keyboard.press("ArrowLeft")
    peak = "150.000 MHz to 150.03125 MHz · 19.0 dB · 2 signals"
    expect(reading).to_have_text(peak)
    expect(bins).to_have_attribute("aria-valuetext", peak)
    chart = page.get_by_role("img", name="Strongest level", exact=False)
    assert "bottom" in (chart.get_attribute("aria-label") or "")
    expect(page.locator(".sweep-spectrum .controls p")).to_contain_text("bottom")
