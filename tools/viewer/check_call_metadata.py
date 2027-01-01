"""Open an invented call and check its observed metadata in the details drawer."""

from playwright.sync_api import Page, expect

from tests.viewer import data
from tools.viewer.check_calls import load
from tools.viewer.check_search import prepare, visit
from tools.viewer.run import Viewer


def compare(page: Page, viewer: Viewer, *, keyboard: bool) -> None:
    hz = 161_250_000
    made = data.Recording("call-metadata", "EX-Example", data.CLOCK_CHANGE, hz)
    made.add(
        "calls",
        "nfm",
        2,
        seconds=3,
        status="audio",
        ctcss_hz=88.5,
        dcs_code="023",
        audio_peak_dbfs=-24,
    )
    load(viewer, made)
    prepare(viewer)
    visit(page, viewer, f"#/calls?freq={hz}&tab=calls")
    opener = page.locator("#view button[data-open]")
    expect(opener).to_have_count(1)
    if keyboard:
        viewer.tab_to(page, opener)
        page.keyboard.press("Enter")
    else:
        opener.click()
    panel = page.locator("#panel")
    expect(panel.get_by_text("CTCSS tone", exact=True)).to_be_visible()
    expect(panel.get_by_text("88.5 Hz", exact=True)).to_be_visible()
    expect(panel.get_by_text("023", exact=True)).to_be_visible()
    expect(panel.get_by_text("-24 dBFS", exact=True)).to_be_visible()
    expect(panel.get_by_text("Audio unavailable when observed", exact=True)).to_be_visible()


def check(page: Page, viewer: Viewer) -> None:
    compare(page, viewer, keyboard=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    compare(page, viewer, keyboard=True)
