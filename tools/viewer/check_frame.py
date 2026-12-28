"""The page around every screen: menu, theme, search box, help and keys."""

from __future__ import annotations

from importlib.resources import files

from playwright.sync_api import Page, expect

from tools.viewer.check_search import prepare, stored
from tools.viewer.run import Viewer

MENU = [
    "Home",
    "Search",
    "Alerts",
    "Catalogue",
    "Collections",
    "Calls",
    "Messages and data",
    "Trunked radio",
    "Map",
    "Recordings",
    "Pictures",
    "Sweep history",
    "Workbench",
    "Unknown signals",
    "Analysis",
    "Live radio",
    "Tags and rules",
    "Listening tests",
]


def _server_only(page: Page, viewer: Viewer) -> bool:
    """Before the package has a page, only the server can be checked. Says so when that happens."""
    if files("airsweeper.viewer").joinpath("static", "index.html").is_file():
        return False
    page.goto(viewer.url + "api/v1/health")
    expect(page.locator("body")).to_contain_text('"state":"ready"')
    print("        the package has no page yet, so this run checked only the server")
    return True


def _menu(page: Page):
    return page.get_by_role("navigation", name="Main").get_by_role("link")


def _arrived(page: Page, name: str) -> None:
    current = page.get_by_role("navigation", name="Main").locator("[aria-current=page]")
    expect(current).to_have_text(name)
    expect(page.get_by_role("main").get_by_role("heading", level=1)).to_be_visible()


def _brightness(page: Page) -> float:
    colour = page.evaluate("getComputedStyle(document.body).backgroundColor")
    red, green, blue = (float(part) for part in colour.split("(")[1].rstrip(")").split(",")[:3])
    return (red + green + blue) / 3


def _hour_with_panel(page: Page, viewer: Viewer, *, keys: bool) -> None:
    """Keep each hour selectable beside Details, even on the 15-hour night."""
    item = stored(viewer, "e.kind='message'")[0]
    page.goto(f"{viewer.url}#/home?night=2025-10-25&item={item}")
    expect(page.get_by_role("complementary", name="Details")).to_be_visible()
    chart = page.get_by_role("figure", name="Records in each hour")
    links = chart.get_by_role("link")
    hour = links.and_(page.locator("[href*='from=2025-10-25T22']"))
    expect(hour).to_be_visible()
    sizes = links.evaluate_all(
        "links => links.map(a => { const r = a.getBoundingClientRect(); return [r.width, r.height]; })"
    )
    assert all(min(size) >= 24 for size in sizes), f"Undersized hourly links: {sizes}"
    if keys:
        viewer.tab_to(page, hour)
        page.keyboard.press("Enter")
    else:
        hour.click()
    _arrived(page, "Search")
    assert "from=2025-10-25T22" in page.url and "to=2025-10-25T23" in page.url


def check(page: Page, viewer: Viewer) -> None:
    if _server_only(page, viewer):
        return
    prepare(viewer)  # the Search screen reads the viewer's own tables
    _hour_with_panel(page, viewer, keys=False)
    page.goto(viewer.url)
    expect(_menu(page)).to_have_text(MENU)
    assert (_brightness(page) > 128) == (viewer.theme == "light"), "the wrong theme is shown"
    assert page.evaluate("fetch('/api/v1/health').then(r => r.json())")["database"]["state"] == (
        "ready"
    )
    _arrived(page, "Home")
    for name in [*MENU[1:], "Home"]:  # Home last, because the page starts there
        _menu(page).get_by_text(name, exact=True).click()
        _arrived(page, name)
    page.go_back()
    _arrived(page, MENU[-1])
    page.reload()
    _arrived(page, MENU[-1])


def keyboard(page: Page, viewer: Viewer) -> None:
    if _server_only(page, viewer):
        return
    prepare(viewer)  # the Search screen reads the viewer's own tables
    _hour_with_panel(page, viewer, keys=True)
    page.goto(viewer.url)
    _arrived(page, "Home")
    calls = _menu(page).get_by_text("Calls", exact=True).locator("xpath=ancestor-or-self::a")
    viewer.tab_to(page, calls)
    page.keyboard.press("Enter")
    _arrived(page, "Calls")
    calls.focus()
    page.keyboard.press("?")
    expect(page.get_by_role("dialog")).to_be_visible()
    page.keyboard.press("Escape")
    # The page takes a closed dialog out a moment later, and gives the focus back as it does so.
    expect(page.locator("dialog")).to_have_count(0)
    expect(calls).to_be_focused()
    page.goto(viewer.url + "#/home")  # a screen with its own search box keeps the key for that
    _arrived(page, "Home")
    page.keyboard.press("/")
    page.keyboard.type("blue kettle")
    page.keyboard.press("Enter")
    _arrived(page, "Search")
    assert "kettle" in page.url, "the words typed in the search box were lost"
