"""Keep the keyboard out of covered viewer regions without disabling visible rows."""

import os
from pathlib import Path

from playwright.sync_api import Locator, Page, expect

from tools.viewer import check_live
from tools.viewer.check_player import until
from tools.viewer.check_recording_strip import start_recording
from tools.viewer.check_search import prepare, rows, settled, visit
from tools.viewer.run import Viewer

viewer_settings = check_live.legacy_settings

HIT = """node => {
  const {left, top, width, height} = node.getBoundingClientRect();
  return node.contains(document.elementFromPoint(left + width / 2, top + height / 2));
}"""


def exercise(page: Page, viewer: Viewer, keys_only: bool, peer: check_live.Radios) -> None:
    prepare(viewer)
    failures: list[str] = []
    drawer = page.locator("#side")
    panel = page.locator("#panel")
    heading = panel.get_by_role("heading", level=2)
    close = panel.get_by_role("button", name="Close details")
    theme = page.locator("#themeb")
    shade = page.locator("#shade")
    more = page.locator("#bottom").get_by_role("button", name="More", include_hidden=True)
    menu = page.get_by_role("button", name="Menu", exact=True, include_hidden=True)
    first, second = rows(page).first, rows(page).nth(1)

    def require(ok: bool, symptom: str) -> None:
        if not ok:
            failures.append(symptom)

    def focused(target: Locator) -> bool:
        return target.evaluate("el => document.activeElement === el")

    def reach(target: Locator) -> None:
        if not focused(target):
            viewer.tab_to(page, target, most=400)

    def press(target: Locator) -> None:
        if keys_only:
            reach(target)
            page.keyboard.press("Enter")
        else:
            target.click()

    def size(width: int) -> None:
        page.set_viewport_size({"width": width, "height": 640})
        until(page, "async () => { await new Promise(requestAnimationFrame); return true; }")

    def shot(name: str, *, full: bool = True) -> None:
        if folder := os.getenv("OVERLAY_ACCESS_SHOTS"):
            path = Path(folder)
            path.mkdir(parents=True, exist_ok=True)
            variant = "keyboard" if keys_only else "pointer"
            page.screenshot(path=path / f"{viewer.theme}-{variant}-{name}.png", full_page=full)

    def below_header(name: str, target: Locator) -> None:
        end, start = target.evaluate("""node => [
          document.querySelector('#top').getBoundingClientRect().bottom,
          node.getBoundingClientRect().top,
        ]""")
        print(f"{name}: header ends at {end:g}, starts at {start:g}", flush=True)
        require(abs(start - end) <= 1, f"{name} does not start below the full header")

    def drawer_state(expanded: bool) -> None:
        value = str(expanded).lower()
        require(
            more.get_attribute("aria-controls") == "side"
            and more.get_attribute("aria-expanded") == value
            and menu.get_attribute("aria-expanded") == value,
            f"More does not report the {'open' if expanded else 'closed'} drawer",
        )

    def wrap_header() -> None:
        # Model larger text so the wrap does not depend on the runner's system font or local zone.
        page.locator("#top .brand").evaluate("node => node.style.fontSize = '200%'")
        menu_y, theme_y = page.evaluate("""() => ['#menub', '#themeb'].map(
          selector => document.querySelector(selector).getBoundingClientRect().top)
        """)
        print(f"320px header: Menu at {menu_y:g}, Theme at {theme_y:g}", flush=True)
        assert theme_y > menu_y + 30, "The header did not wrap at 320px"

    size(320)
    visit(page, viewer, "#/search?q=kettle")
    settled(page)
    wrap_header()
    press(more)
    expect(drawer).to_be_visible()
    drawer_state(True)
    below_header("Drawer", drawer)
    below_header("Shade", shade)
    require(theme.evaluate(HIT), "The open drawer or shade covers the theme control")
    shot("drawer", full=False)
    for key in ("Shift+Tab", "Tab"):
        reach(drawer.get_by_role("link", name="Home", exact=True))
        for _ in range(drawer.get_by_role("link").count() + 1):
            page.keyboard.press(key)
            if not drawer.evaluate("el => el.contains(document.activeElement)"):
                failures.append(f"{key} escapes the open drawer")
                break
    reach(drawer.get_by_role("link", name="Home", exact=True))
    page.keyboard.press("Escape")
    expect(drawer).to_be_hidden()
    drawer_state(False)
    require(focused(more), "Escape from the drawer does not return to More")

    press(menu)
    expect(drawer).to_be_visible()
    if keys_only:
        page.keyboard.press("Escape")
    else:
        page.locator("#shade").click(position={"x": 310, "y": 100})
    expect(drawer).to_be_hidden()
    require(focused(menu), "Closing the drawer does not return to the header Menu")

    # Focus Close before the real item reply supplies the panel title and controls.
    page.evaluate("""() => {
        const fetch = window.fetch;
        const ready = new Promise(resolve => { window.releaseItem = resolve; });
        window.fetch = async (...args) => {
            if (String(args[0]).includes("/items/")) await ready;
            return fetch(...args);
        };
    }""")
    press(first)
    expect(heading).to_be_focused()
    expect(heading).to_have_text("Details")
    page.keyboard.press("Shift+Tab")
    expect(close).to_be_focused()
    page.evaluate("window.releaseItem()")
    expect(heading).not_to_have_text("Details")
    expect(close).to_be_focused()
    below_header("Details at 320px", panel)
    page.keyboard.press("Shift+Tab")
    expect(theme).to_be_focused()
    require(theme.evaluate(HIT), "Details covers the keyboard-focused theme control")
    shot("details", full=False)
    behind = False
    for _ in range(4):
        page.keyboard.press("Shift+Tab")
        behind |= page.locator("#main").evaluate("el => el.contains(document.activeElement)")
    require(not behind, "Shift+Tab from Close details reaches the covered list")

    # Forward Tab still reaches both navigation controls inside the full-width Details.
    reach(close)
    for name in ("Previous item", "Next item"):
        page.keyboard.press("Tab")
        expect(panel.get_by_role("button", name=name)).to_be_focused()

    # A native action dialog closes first; the Details remain open and keep their focus.
    tag = panel.get_by_role("button", name="Tag", exact=True)
    press(tag)
    dialog = page.get_by_role("dialog", name="Add a tag")
    expect(dialog.get_by_role("textbox", name="Tag")).to_be_focused()
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(tag).to_be_focused()

    press(more)
    expect(drawer).to_be_visible()
    require(panel.get_attribute("inert") is not None, "Drawer leaves Details interactive")
    page.keyboard.press("Escape")
    expect(drawer).to_be_hidden()
    expect(close).to_be_visible()
    require(focused(more), "Escape above Details does not return to More")
    require(
        page.locator("#main").get_attribute("inert") is not None,
        "Closing the drawer re-enables covered rows",
    )

    for width in (641, 1024, 1180, 1181):
        size(width)
        expect(close).to_be_visible()
        below_header(f"Details at {width}px", panel)
        if width == 1024:
            expect(page.locator("#view .filters")).not_to_have_attribute("open", "")
        reach(second)
    size(640)
    require(focused(heading), "Narrowing Details leaves focus outside the full-width panel")
    size(1024)
    if keys_only:
        press(second)
    else:
        second.click(position={"x": 10, "y": 10})
    shot("partial")
    expect(heading).to_be_focused()
    size(320)
    below_header("Details after narrowing to 320px", panel)
    if keys_only:
        page.keyboard.press("Escape")
    else:
        press(close)
    expect(panel).to_be_hidden()
    require(focused(second), "Closing Details does not return to the row that opened it")

    press(more)
    size(900)
    expect(drawer).to_be_visible()
    below_header("Drawer at 900px", drawer)
    page.keyboard.press("Escape")
    expect(drawer).to_be_hidden()
    require(focused(menu), "Closing a widened drawer loses focus when More is hidden")
    press(menu)
    size(901)
    expect(drawer).to_be_visible()  # the desktop sidebar is not an overlay
    drawer_state(False)
    reach(first)
    size(320)
    require(not drawer.is_visible(), "Returning to mobile reopens the old drawer")
    if drawer.is_visible():  # close it on the base so the route check still runs
        page.keyboard.press("Escape")
    press(first)
    press(more)
    press(drawer.get_by_role("link", name="Calls", exact=True))
    expect(page.get_by_role("heading", name="Calls", level=1)).to_be_focused()
    expect(drawer).to_be_hidden()
    expect(panel).to_be_hidden()
    drawer_state(False)
    reach(more)

    # Back restores the open Details, not the row now covered by them.
    page.go_back()
    expect(heading).to_be_visible()
    require(focused(heading), "Back to full-width Details leaves focus behind the panel")
    expect(drawer).to_be_hidden()

    start_recording(peer)
    visit(page, viewer, "#/search")
    settled(page)
    wrap_header()
    strip = page.get_by_role("region", name="Live recordings")
    stop = strip.get_by_role("button", name="Stop A")
    expect(stop).to_be_enabled()
    # Sticky clearance matters after the strip would otherwise scroll behind the header.
    page.keyboard.press("PageDown")
    until(page, "() => window.scrollY > document.querySelector('#strip').offsetHeight")
    below_header("Scrolled recording strip at 320px", strip)
    require(stop.evaluate(HIT), "The scrolled recording strip's Stop control is covered")
    shot("strip", full=False)

    assert not failures, "Overlay access failures:\n" + "\n".join(failures)


def check(page: Page, viewer: Viewer) -> None:
    with check_live.service() as peer:
        exercise(page, viewer, False, peer)


def keyboard(page: Page, viewer: Viewer) -> None:
    with check_live.service() as peer:
        exercise(page, viewer, True, peer)
