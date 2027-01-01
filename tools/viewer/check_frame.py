"""The page around every screen: menu, theme, search box, help and keys."""

from __future__ import annotations

from importlib.resources import files

from playwright.sync_api import Page, expect

from tools.viewer.check_player import until
from tools.viewer.check_search import prepare, stored
from tools.viewer.check_shortcuts import close_help, option
from tools.viewer.run import Viewer

MENU = [
    "Home",
    "Day",
    "Following",
    "Alerts",
    "Search",
    "Saved views",
    "Calls",
    "Messages and data",
    "Map",
    "Pictures",
    "Live radio",
    "Workbench",
    "Sweep history",
    "Channels",
    "Trunked radio",
    "Unknown signals",
    "Analysis",
    "Catalogue",
    "Collections",
    "Identities",
    "Recordings and jobs",
    "Jobs Centre",
    "Tags and rules",
    "Listening tests",
    "Coverage",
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
    sidebar = page.get_by_role("navigation", name="Main")
    for group, destination in (
        ("Briefing", "Following"),
        ("Explore", "Saved views"),
        ("RF & Analysis", "Live radio"),
        ("Library", "Identities"),
        ("System", "Coverage"),
    ):
        section = sidebar.get_by_role("group", name=group)
        expect(section.get_by_role("link", name=destination)).to_be_visible()
    expect(_menu(page)).to_have_text(MENU)
    assert (_brightness(page) > 128) == (viewer.theme == "light"), "the wrong theme is shown"
    assert page.evaluate("fetch('/api/v1/health').then(r => r.json())")["database"]["state"] == (
        "ready"
    )
    _arrived(page, "Home")
    for name in [*MENU[1:], "Home"]:  # Home last, because the page starts there
        _menu(page).get_by_text(name, exact=True).click()
        _arrived(page, name)
        if name == "Live radio":
            audio = page.locator("#view audio")
            indicator = sidebar.get_by_role("img", name="Playing")
            audio.dispatch_event("playing")
            expect(indicator).to_be_visible()
            audio.dispatch_event("pause")
            expect(indicator).to_be_hidden()
    page.go_back()
    _arrived(page, MENU[-1])
    page.reload()
    _arrived(page, MENU[-1])
    page.keyboard.press("?")
    option(page).uncheck()
    close_help(page)
    page.keyboard.press("[")
    expect(sidebar.get_by_role("button", name="Collapse sidebar")).to_be_visible()
    sidebar.get_by_role("button", name="Collapse sidebar").click()
    expect(sidebar.get_by_role("button", name="Expand sidebar")).to_be_focused()
    page.reload()
    _arrived(page, MENU[-1])
    until(page, "document.querySelector('#side').offsetWidth === 56")
    sidebar.get_by_role("link", name="Saved views").click()
    _arrived(page, "Saved views")
    assert page.url.endswith("#/tags?tab=saved")
    page.set_viewport_size({"width": 400, "height": 800})
    page.locator("#menub").click()
    expect(sidebar.get_by_role("button", name="Expand sidebar")).to_be_hidden()
    until(page, "document.querySelector('#side').offsetWidth > 56")
    expect(sidebar.get_by_role("link", name="Home")).to_be_focused()
    page.keyboard.press("Escape")
    expect(page.locator("#menub")).to_be_focused()
    page.set_viewport_size({"width": 1200, "height": 800})
    until(page, "document.querySelector('#side').offsetWidth === 56")
    sidebar.get_by_role("button", name="Expand sidebar").click()
    expect(sidebar.get_by_role("button", name="Collapse sidebar")).to_be_focused()


def keyboard(page: Page, viewer: Viewer) -> None:
    if _server_only(page, viewer):
        return
    prepare(viewer)  # the Search screen reads the viewer's own tables
    _hour_with_panel(page, viewer, keys=True)
    page.goto(viewer.url)
    _arrived(page, "Home")
    page.locator("#topq").focus()
    page.keyboard.press("[")
    expect(page.locator("#topq")).to_have_value("[")
    expect(page.get_by_role("button", name="Collapse sidebar")).to_be_visible()
    page.locator("#topq").fill("")
    page.locator("#main").focus()
    page.keyboard.press("[")
    until(page, "document.querySelector('#side').offsetWidth === 56")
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
    page.keyboard.press("Control+k")
    command = page.get_by_role("searchbox", name="Find a command")
    expect(command).to_be_focused()
    page.keyboard.type("workbench")
    page.keyboard.press("Enter")
    _arrived(page, "Workbench")
    page.keyboard.press("Meta+k")
    expect(command).to_be_focused()
    page.keyboard.type("153.025")
    choices = page.get_by_role("dialog").get_by_role("link")
    expect(choices).to_have_count(3)
    expect(choices.nth(1)).to_have_attribute("href", "#/live?hz=153025000")
    expect(choices.nth(2)).to_have_attribute("href", "#/sweep?hz=153025000&hidden=show")
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    _arrived(page, "Search")
    assert page.url.endswith("#/search?freq=153025000")
