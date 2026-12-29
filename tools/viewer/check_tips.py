"""Read, dismiss and revisit the viewer's floating hints with a pointer or keyboard."""

from urllib.parse import parse_qsl, urlencode, urlsplit

from playwright.sync_api import Locator, Page, expect

from tools.viewer.check_player import until
from tools.viewer.check_search import prepare, rows, visit
from tools.viewer.run import Viewer


def evening(page: Page) -> Locator:
    return page.get_by_role("button", name="First evening", exact=True)


def shown(page: Page) -> Locator:
    tip = page.locator(".tip")
    expect(tip).to_contain_text("18:00 to midnight")
    expect(tip).to_be_visible()
    return tip


def check(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    visit(page, viewer, "#/analysis")
    trigger = evening(page)
    trigger.hover()
    tip = shown(page)
    box = tip.bounding_box()
    assert box is not None
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2, steps=4)
    assert tip.evaluate("el => !el.hidden && el.matches(':hover')"), (
        "the pointer could not enter the visible tooltip"
    )
    # Wait past the trip between the button and its hint, without making a new pointer move.
    page.clock.install()
    page.clock.fast_forward(1000)
    expect(tip).to_be_visible()
    away = page.get_by_role("heading", name="Analysis", level=1)
    away.hover()
    until(page, "document.querySelector('.tip').hidden")

    trigger.hover()
    shown(page)
    page.keyboard.press("Escape")
    expect(tip).to_be_hidden()
    trigger.hover(position={"x": 5, "y": 5})
    expect(tip).to_be_hidden()
    away.hover()
    trigger.hover()
    shown(page)

    # An already hovered hint must not take Escape from a modal that opens over it.
    page.keyboard.press("?")
    help_dialog = page.get_by_role("dialog", name="Keyboard shortcuts", exact=True)
    expect(help_dialog).to_be_visible()
    page.keyboard.press("Escape")
    expect(help_dialog, "Escape did not close the keyboard shortcuts dialog").to_be_hidden()
    away.hover()
    trigger.hover()
    shown(page)


def keyboard(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    visit(page, viewer)
    viewer.tab_to(page, rows(page).first)
    page.keyboard.press("Enter")
    panel = page.locator("#panel")
    expect(panel.get_by_role("heading", level=2)).to_be_visible()
    params = dict(parse_qsl(urlsplit(page.url).fragment.partition("?")[2]))
    item = {name: params[name] for name in ("item", "rec") if name in params}
    analysis = "#/analysis?" + urlencode(item)
    visit(page, viewer, analysis)
    expect(panel.get_by_role("heading", level=2)).to_be_visible()
    trigger = evening(page)
    viewer.tab_to(page, trigger)
    tip = shown(page)
    page.keyboard.press("Escape")
    assert tip.is_hidden(), "Escape left the focused tooltip visible"
    expect(panel).to_be_visible()
    expect(trigger).to_be_focused()
    page.keyboard.press("Tab")
    page.keyboard.press("Shift+Tab")
    shown(page)
    page.keyboard.press("Tab")
    until(page, "document.querySelector('.tip').hidden")
    viewer.tab_to(page, page.get_by_role("button", name="Compare", exact=True))
    page.keyboard.press("Escape")
    expect(panel).to_be_hidden()

    # The narrow drawer covers the Analysis tip's trigger. Check Escape for each
    # in turn, after Analysis has finished laying out.
    page.set_viewport_size({"width": 900, "height": 1100})
    visit(page, viewer, "#/analysis")
    until(
        page,
        "document.querySelector('#side a[aria-current=page]') && "
        "document.querySelectorAll('.comparisons section.period').length === 2",
    )
    expect(trigger).to_be_in_viewport(ratio=1)
    menu = page.get_by_role("button", name="Menu", exact=True)
    viewer.tab_to(page, menu)
    page.keyboard.press("Enter")
    expect(menu).to_have_attribute("aria-expanded", "true")
    links = page.get_by_role("navigation", name="Main").get_by_role("link")
    expect(links.first).to_be_focused()
    expect(links.last).to_be_in_viewport(ratio=1)
    page.keyboard.press("Shift+Tab")
    expect(links.last, "Shift+Tab must stay inside the open drawer").to_be_focused()
    expect(tip).to_be_hidden()
    page.keyboard.press("Escape")
    expect(menu).to_have_attribute("aria-expanded", "false")
    expect(menu).to_be_focused()
    viewer.tab_to(page, trigger)
    shown(page)
    page.keyboard.press("Escape")
    expect(tip).to_be_hidden()
    expect(trigger).to_be_focused()

    page.set_viewport_size({"width": 1440, "height": 900})
    visit(page, viewer, analysis)
    expect(panel.get_by_role("heading", level=2)).to_be_visible()
    viewer.tab_to(page, trigger)
    shown(page)
