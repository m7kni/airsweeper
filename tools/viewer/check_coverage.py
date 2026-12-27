"""Walk from a gap in word search to coverage, using the invented evening."""

from urllib.parse import parse_qs

from playwright.sync_api import Page, expect

from airsweeper.viewer import refresh
from tools.viewer.check_search import arrive, catch_up, prepare, settled
from tools.viewer.run import Viewer

EDITS = True


def check(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    page.goto(viewer.url + "#/search?q=unfindable&kind=call&check=none&receiver=EX-Receiver-1")
    settled(page)
    expect(page.get_by_text("have no searchable text", exact=False)).to_be_visible()
    page.get_by_role("button", name="Meaning", exact=True).click()
    expect(page.get_by_role("button", name="Send words and search")).to_be_disabled()
    page.get_by_role("button", name="Exact", exact=True).click()
    settled(page)
    assert parse_qs(page.url.split("?")[1]) == {
        "q": ["unfindable"],
        "kind": ["call"],
        "check": ["none"],
        "receiver": ["EX-Receiver-1"],
    }
    page.get_by_role("link", name="Search coverage", exact=True).click()
    expect(page.get_by_role("table", name="Exact and fuzzy search")).to_be_visible()
    expect(page.get_by_role("button", name="Send batch for indexing")).to_be_disabled()


def keyboard(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    page.goto(viewer.url + "#/search?q=rain&mode=meaning")
    link = page.get_by_role("link", name="Coverage and settings")
    expect(link).to_be_visible()
    viewer.tab_to(page, link)
    # Keep the new recording uncounted until the page offers a refresh.
    viewer.pg.execute("SELECT pg_advisory_lock(%s)", (refresh._LOCK,))
    try:
        arrive(viewer, "pending", *("Example text" for _ in range(1001)))
        page.keyboard.press("Enter")
        update = page.get_by_role("button", name="Refresh coverage")
        expect(page.get_by_role("heading", name="Estimate pending")).to_be_visible()
    finally:
        viewer.pg.execute("SELECT pg_advisory_unlock(%s)", (refresh._LOCK,))
    catch_up(viewer)
    expect(page.get_by_role("table", name="Exact and fuzzy search")).to_be_visible()
    daily = page.get_by_role("spinbutton", name="Daily word limit")
    viewer.tab_to(page, daily)
    page.keyboard.press("ControlOrMeta+a")
    page.keyboard.type("7")
    viewer.tab_to(page, update)
    page.keyboard.press("Enter")
    expect(page.get_by_role("heading", name="Next batch")).to_be_visible()
    expect(daily).to_have_value("7")
    expect(update).to_be_focused()
    expect(page.get_by_text("Unsaved changes", exact=False)).to_be_visible()
    viewer.tab_to(page, page.get_by_role("link", name="Back to search"))
    page.keyboard.press("Enter")
    expect(page.get_by_role("button", name="Send words and search")).to_be_disabled()
    expect(page.get_by_role("searchbox", name="Search", exact=True)).to_have_value("rain")
