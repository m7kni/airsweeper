"""Reload, resume and select from a long result list, using the viewer's own database."""

from playwright.sync_api import Page, expect

from tools.viewer.check_search import HOLD, WAIT, arrive, land, prepare, rows, settled, shown, visit
from tools.viewer.run import Viewer


def check(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    page.add_init_script(HOLD)
    land(page, viewer)
    page.evaluate(WAIT)
    page.evaluate("location.hash = '#/search'")
    expect(rows(page)).to_have_count(50)
    clock = page.locator(".count svg").bounding_box()
    assert clock and max(clock["width"], clock["height"]) <= 20
    page.evaluate("window.letGo()")
    settled(page)
    page.get_by_role("button", name="Show more").click()
    expect(rows(page)).to_have_count(100)
    picks = page.locator(".pick input")
    for i in (52, 55):
        picks.nth(i).check()
    rows(page).nth(55).click()
    expect(page.locator("#panel")).to_be_visible()
    actions = page.locator(".rbar .with")
    assert actions.evaluate("e => e.scrollWidth <= e.clientWidth")
    before = shown(page)
    y = page.evaluate("scrollY")
    assert y > 0
    page.reload()
    settled(page)
    expect(rows(page)).to_have_count(100)
    assert shown(page) == before
    expect(page.locator(".pick input:checked")).to_have_count(2)
    for i in (52, 55):
        expect(picks.nth(i)).to_be_checked()
    expect(page.locator(".rbar").get_by_role("button", name="Tag 2 items")).to_be_visible()
    expect(page.locator(".rows .open")).to_have_attribute("data-key", before[55])
    assert abs(page.evaluate("scrollY") - y) < 5
    page.keyboard.press("Escape")
    expect(rows(page).nth(55)).to_be_focused()

    # A new arrival pushes the last choice off this page. Never widen the action silently.
    picks.last.check()
    arrive(viewer, "newest", "Something later")
    page.reload()
    expect(rows(page)).to_have_count(100)
    assert shown(page)[1:] == before[:-1]
    bar = page.locator(".rbar")
    expect(bar.get_by_role("alert")).to_be_visible()
    expect(bar.locator("[data-name=tag], [data-name=export]")).to_have_count(0)
    page.reload()
    bar.get_by_role("button", name="Use all matches").click()
    expect(bar.locator("[data-name=tag]")).to_be_visible()


def keyboard(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    visit(page, viewer, "#/calls?tab=calls")
    settled(page)
    page.get_by_role("button", name="Show more").press("Enter")
    expect(rows(page).nth(50)).to_be_focused()
    page.keyboard.press("j")
    page.keyboard.press("j")
    page.keyboard.press("Shift+Tab")
    page.keyboard.press("Space")
    page.keyboard.press("Tab")
    page.keyboard.press("Enter")
    expect(page.locator("#panel")).to_be_visible()
    key = shown(page)[52]
    page.reload()
    expect(page.locator(".rows .open")).to_have_attribute("data-key", key)
    expect(page.locator(".rows .open input")).to_be_checked()
    page.keyboard.press("Escape")
    expect(rows(page).nth(52)).to_be_focused()
