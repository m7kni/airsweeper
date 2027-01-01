"""Discover and use keyboard shortcuts against the viewer and its invented data."""

import re
from urllib.parse import urlsplit

from playwright.sync_api import Page, expect

from tests.viewer.data import positions
from tools.viewer.check_calls import load
from tools.viewer.check_search import prepare, rows, visit
from tools.viewer.check_shortcuts import close_help, help_button, option, press
from tools.viewer.run import Viewer


def check(page: Page, viewer: Viewer) -> None:
    load(viewer, positions.recordings()[0])
    prepare(viewer)
    visit(page, viewer)
    first = rows(page).first
    expect(first).to_be_visible()
    press(page, "?")
    help_dialog = page.get_by_role("dialog", name="Keyboard shortcuts")
    expect(
        help_dialog.get_by_text("Ctrl/Cmd + K", exact=True),
        "Keyboard help does not list the command palette shortcut",
    ).to_be_visible()
    expect(help_dialog.get_by_text("Select or clear the focused result")).to_be_visible()
    for text in ("Toggle tracks", "Toggle labels", "Fit all points", "Isolate or clear a station"):
        expect(help_dialog.get_by_text(text, exact=True)).to_be_visible()
    destinations = (
        ("d", "Day", "day", "Daily summary"),
        ("a", "Alerts", "alerts", "Alerts"),
        ("e", "Messages and data", "messages", "Messages and data"),
        ("m", "Map", "map", "Map"),
        ("r", "Recordings and jobs", "recordings", "Recordings"),
        ("j", "Jobs Centre", "jobs", "Jobs Centre"),
    )
    for key, label, _, _ in destinations:
        row = help_dialog.locator("dl > div").filter(has_text=f"g then {key}")
        expect(row.get_by_text(label, exact=True)).to_be_visible()
    close_help(page)

    press(page, "/", "g", "m", "x", "?")
    query = page.locator("#view input[type=search]")
    expect(query).to_have_value("gmx?")
    expect(query).to_be_focused()
    expect(help_dialog).not_to_be_visible()
    assert urlsplit(page.url).fragment == "/search"

    pick = page.get_by_role("checkbox", name=re.compile("^Select:")).first
    viewer.tab_to(page, first)
    press(page, "x")
    expect(pick).to_be_checked()
    press(page, "x")
    expect(pick).not_to_be_checked()
    expect(first).to_be_focused()

    # Open help from the result so closing it puts us back on that result.
    press(page, "?")
    toggle = option(page)
    viewer.tab_to(page, toggle)
    press(page, "Space")
    expect(toggle).not_to_be_checked()
    close_help(page)
    expect(first).to_be_focused()
    press(page, "x", "g", "m", "?")
    expect(first).to_be_focused()
    expect(pick).not_to_be_checked()
    expect(help_dialog).not_to_be_visible()
    assert urlsplit(page.url).fragment == "/search"

    palette = page.get_by_role("dialog", name="Command palette")
    for shortcut in ("Control+k", "Meta+k"):
        press(page, shortcut)
        expect(palette.get_by_role("searchbox", name="Find a command")).to_be_focused()
        press(page, "g", "m", "?", "x")
        expect(palette.get_by_role("searchbox")).to_have_value("gm?x")
        press(page, "Escape")
        expect(palette).not_to_be_visible()
        expect(first).to_be_focused()

    # The header is before the result list; do not tab through every remaining row.
    header_help = help_button(page)
    for _ in range(100):
        press(page, "Shift+Tab")
        if header_help.evaluate("node => node === document.activeElement"):
            break
    expect(header_help, "Shift+Tab did not reach keyboard help in the header").to_be_focused()
    press(page, "Enter")
    viewer.tab_to(page, option(page))
    press(page, "Space")
    expect(option(page)).to_be_checked()
    close_help(page)
    for key, _, path, heading in destinations:
        press(page, "g", key)
        expect(page).to_have_url(re.compile(rf"#/({path})(?:\?|$)"))
        expect(page.locator(f'#side a[href="#/{path}"]')).to_have_attribute("aria-current", "page")
        expect(page.get_by_role("heading", name=heading, exact=True, level=1)).to_be_visible()

    visit(page, viewer, f"#/map?from={positions.START}&to={positions.END}")
    grid = page.get_by_role("region", name=re.compile("^Position grid"))
    expect(grid.get_by_role("button").first).to_be_visible()
    viewer.tab_to(page, grid)
    tracks = page.get_by_role("button", name="Tracks (T)")
    labels = page.get_by_role("button", name="Labels (L)")
    press(page, "t", "l")
    expect(tracks).to_have_attribute("aria-pressed", "false")
    expect(labels).to_have_attribute("aria-pressed", "false")
    press(page, "i")
    station = page.get_by_label("Station on this page")
    expect(station).not_to_have_value("")
    press(page, "i")
    expect(station).to_have_value("")
    press(page, "g", "h")  # Home takes precedence over fitting the map.
    expect(page.get_by_role("heading", name="Home", level=1)).to_be_visible()
    press(page, "?")  # Leave the help visible for optional light and dark captures.
    expect(help_dialog).to_be_visible()


keyboard = check
