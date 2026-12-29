"""Select one result through its checkbox, surrounding label and keyboard."""

from playwright.sync_api import Page, expect

from tools.viewer.check_results import selection_targets
from tools.viewer.check_search import prepare, rows, settled, visit
from tools.viewer.run import Viewer


def check(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    visit(page, viewer, "#/calls?tab=calls")
    settled(page)
    box = page.locator(".pick input").nth(1)
    value = box.input_value()
    page.evaluate("""() => {
        window.changes = [];
        window.hits = [];
        document.addEventListener('pointerdown', e => hits.push(e.target.tagName));
        document.addEventListener('change', e => changes.push(e.target.value));
    }""")
    checked = False
    # Corners one pixel inside each target, plus the centre and the top label padding.
    corners = [(0, 0), (1, 0), (0, 1), (1, 1)]
    label = page.locator(".pick").nth(1)
    for target, extra in ((box, (0.5, 0.5)), (label, (0.5, 0))):
        for dx, dy in [*corners, extra]:
            # The selection toolbar can move the row. Measure again before each press.
            rect = target.bounding_box()
            assert rect
            x = rect["x"] + 1 + dx * (rect["width"] - 2)
            y = rect["y"] + 1 + dy * (rect["height"] - 2)
            page.mouse.click(x, y)
            checked = not checked
            assert page.evaluate("changes.splice(0)") == [value], (target, x, y)
            expect(box).to_be_checked(checked=checked)
            expect(page.locator(".pick input:checked")).to_have_count(int(checked))
            expect(page.locator("#panel")).to_be_hidden()
    assert page.evaluate("hits") == ["INPUT"] * 5 + ["LABEL"] * 5
    selection_targets(page)


def keyboard(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    visit(page, viewer, "#/calls?tab=calls")
    settled(page)
    for mode in ("active", "none"):
        page.emulate_media(forced_colors=mode)
        rows(page).nth(1).press("Shift+Tab")
        box = page.locator(".pick input").nth(1)
        expect(box).to_be_focused()
        for checked in (True, False):
            page.keyboard.press("Space")
            expect(box).to_be_checked(checked=checked)
            expect(box).to_be_focused()
            expect(page.locator("#panel")).to_be_hidden()
        selection_targets(page)
