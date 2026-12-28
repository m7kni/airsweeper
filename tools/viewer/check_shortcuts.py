"""Turn the Viewer's single-key shortcuts off and back on from the keyboard."""

from __future__ import annotations

from playwright.sync_api import Locator, Page, expect

from tools.viewer.check_player import until
from tools.viewer.check_search import prepare, rows, visit
from tools.viewer.run import Viewer


def help_button(page: Page) -> Locator:
    return page.get_by_role("button", name="Keyboard shortcuts")


def option(page: Page) -> Locator:
    dialog = page.get_by_role("dialog", name="Keyboard shortcuts")
    expect(dialog).to_be_visible()
    toggle = dialog.get_by_role("checkbox", name="Enable single-key shortcuts")
    assert toggle.is_visible(), "Single-key shortcut opt-out is missing"
    return toggle


def press(page: Page, *keys: str) -> None:
    for key in keys:
        page.keyboard.press(key)


def activate(page: Page, viewer: Viewer, target: Locator) -> None:
    viewer.tab_to(page, target)
    press(page, "Enter")


def close_help(page: Page) -> None:
    press(page, "Escape")
    until(page, "!document.querySelector('dialog[open]')")


def journey(page: Page, viewer: Viewer, *, by_keyboard: bool) -> None:
    prepare(viewer)
    visit(page, viewer)
    first = rows(page).first
    expect(first).to_be_visible()
    theme = page.locator("#themeb")
    search = page.get_by_role("searchbox", name="Search everything")
    viewer.tab_to(page, search)
    press(page, "g", "c", "/")
    expect(search).to_have_value("gc/")  # even when enabled, typing does not run commands
    viewer.tab_to(page, theme)
    press(page, "?")
    toggle = option(page)
    expect(toggle).to_be_checked()

    other = page.context.new_page()
    try:
        visit(other, viewer)
        expect(rows(other).first).to_be_visible()
        activate(other, viewer, help_button(other))
        other_toggle = option(other)

        if by_keyboard:
            viewer.tab_to(page, toggle)
            press(page, "Space")
        else:
            toggle.uncheck()
        expect(toggle).not_to_be_checked()
        expect(other_toggle).not_to_be_checked()
        close_help(page)

        expect(theme).to_be_focused()
        press(page, "/", "j", "k", "?", "g", "c")
        assert theme.evaluate("el => el === document.activeElement"), "a shortcut moved focus"
        assert not page.locator("dialog[open]").count(), "a shortcut opened a dialog"
        assert page.evaluate("location.hash") == "#/search", "a chord left Search"

        activate(page, viewer, first)
        panel = page.get_by_role("complementary", name="Details")
        expect(panel).to_be_visible()
        press(page, "Escape")
        expect(panel).to_be_hidden()
        page.reload()
        expect(first).to_be_visible()
        assert "/" not in (search.get_attribute("placeholder") or "")

        # A new visit starts without restoring the previously focused result.
        visit(page, viewer)
        expect(first).to_be_visible()
        assert page.evaluate("document.activeElement === document.body")
        press(page, "/", "g", "c")
        assert page.evaluate(
            "document.activeElement === document.body && location.hash === '#/search'"
        )

        # The header still has a way back to the preference at phone widths.
        page.set_viewport_size({"width": 390, "height": 844})
        menu = page.get_by_role("button", name="Menu", exact=True)
        activate(page, viewer, menu)
        expect(menu).to_have_attribute("aria-expanded", "true")
        press(page, "Escape")
        expect(menu).to_have_attribute("aria-expanded", "false")
        expect(menu).to_be_focused()
        activate(page, viewer, help_button(page))
        expect(option(page)).not_to_be_checked()
        viewer.tab_to(page, toggle)
        press(page, "Space")
        expect(other_toggle).to_be_checked()
        close_help(page)
        page.set_viewport_size({"width": 1440, "height": 900})

        # A chord started before an opt-out in another tab must not finish after re-enabling.
        # Keep the chord inside its time window regardless of how long storage events take.
        page.clock.set_fixed_time(page.evaluate("Date.now()"))
        press(page, "g")
        viewer.tab_to(other, other_toggle)
        press(other, "Space")
        until(page, "!document.querySelector('#topq').placeholder.includes('/')")
        press(other, "Space")
        until(page, "document.querySelector('#topq').placeholder.includes('/')")
        press(page, "c")
        assert page.evaluate("location.hash") == "#/search", "an old chord survived opt-out"
        press(page, "g", "c")
        until(page, "location.hash === '#/calls'")
        expect(
            page.get_by_role("heading", name="Calls and conversations", exact=True)
        ).to_be_visible()

        # Keep the new control visible in the runner's light and dark captures.
        press(page, "?")
        expect(option(page)).to_be_checked()
        viewer.tab_to(page, toggle)
        press(page, "Space")
    finally:
        other.close()


def check(page: Page, viewer: Viewer) -> None:
    journey(page, viewer, by_keyboard=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    journey(page, viewer, by_keyboard=True)
