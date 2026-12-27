"""Walk from a gap in word search to coverage, using the invented evening."""

from urllib.parse import parse_qs

from playwright.sync_api import Page, expect

from tools.viewer.check_search import prepare, settled
from tools.viewer.run import Viewer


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
    page.keyboard.press("Enter")
    expect(page.get_by_role("table", name="Exact and fuzzy search")).to_be_visible()
    viewer.tab_to(page, page.get_by_role("link", name="Back to search"))
    page.keyboard.press("Enter")
    expect(page.get_by_role("button", name="Send words and search")).to_be_disabled()
    expect(page.get_by_role("searchbox", name="Search", exact=True)).to_have_value("rain")
