"""The page around every screen: menu, theme, search box, help and keys."""

from __future__ import annotations

from importlib.resources import files

from playwright.sync_api import Page, expect

from tools.viewer.run import Viewer

MENU = [
    "Home",
    "Search",
    "Calls",
    "Messages and data",
    "Trunked radio",
    "Map",
    "Recordings",
    "Pictures",
    "Workbench",
    "Unknown signals",
    "Analysis",
    "Live radio",
    "Tags and rules",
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


def check(page: Page, viewer: Viewer) -> None:
    if _server_only(page, viewer):
        return
    page.goto(viewer.url)
    expect(_menu(page)).to_have_text(MENU)
    assert (_brightness(page) > 128) == (viewer.theme == "light"), "the wrong theme is shown"
    assert page.evaluate("fetch('/api/v1/health').then(r => r.json())")["database"]["state"] == (
        "ready"
    )
    for name in MENU:
        _menu(page).get_by_text(name, exact=True).click()
        _arrived(page, name)
    page.go_back()
    _arrived(page, MENU[-2])
    page.reload()
    _arrived(page, MENU[-2])


def keyboard(page: Page, viewer: Viewer) -> None:
    if _server_only(page, viewer):
        return
    page.goto(viewer.url)
    _arrived(page, "Home")
    viewer.tab_to(
        page, _menu(page).get_by_text("Calls", exact=True).locator("xpath=ancestor-or-self::a")
    )
    page.keyboard.press("Enter")
    _arrived(page, "Calls")
    page.keyboard.press("?")
    dialog = page.get_by_role("dialog")
    expect(dialog).to_be_visible()
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)
    page.keyboard.press("/")
    page.keyboard.type("blue kettle")
    page.keyboard.press("Enter")
    _arrived(page, "Search")
    assert "kettle" in page.url, "the words typed in the search box were lost"
