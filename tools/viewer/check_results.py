"""Reload, resume and select from a long result list, using the viewer's own database."""

from playwright.sync_api import Page, expect

from tools.viewer.check_player import until
from tools.viewer.check_search import (
    HOLD,
    WAIT,
    arrive,
    count,
    land,
    prepare,
    rows,
    settled,
    shown,
    slow,
    visit,
)
from tools.viewer.run import Viewer

EDITS = True


def check(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    page.add_init_script(HOLD)
    # The list can show a full page before the separate counter finds its first match.
    land(page, viewer)
    page.evaluate(WAIT)
    page.evaluate("location.hash = '#/search?length=1..'")
    expect(rows(page)).to_have_count(50)
    # The filter choices also scan events. Let them finish before slowing every row.
    expect(page.get_by_role("checkbox", name="EX-Receiver-1", exact=True)).to_be_visible()
    with slow(viewer, 0.02):
        page.evaluate("window.letGo()")
        settled(page, "working")
        progress = int(count(page).inner_text().split()[0].replace(",", ""))
        assert progress >= rows(page).count()
    settled(page)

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
    _edit_one(page)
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


def _edit_one(page: Page) -> None:
    # No ticked rows: editing the open item must still keep the second page.
    before = shown(page)
    rows(page).nth(55).click()
    expect(page.locator("#panel h2").first).to_be_visible()
    y = page.evaluate("scrollY")
    assert y > 0
    page.keyboard.press("t")
    dialog = page.get_by_role("dialog")
    dialog.get_by_role("textbox", name="Tag").fill("Example label")
    dialog.get_by_role("button", name="Add tag", exact=True).click()
    expect(page.locator("#panel")).to_contain_text("Example label")
    settled(page)
    expect(rows(page)).to_have_count(100)
    assert shown(page) == before
    opened = page.locator(".rows .open")
    expect(opened).to_have_attribute("data-key", before[55])
    expect(opened).to_contain_text("Example label")
    until(page, "y => Math.abs(scrollY - y) < 5", arg=y)
    page.keyboard.press("Escape")
    expect(rows(page).nth(55)).to_be_focused()


def keyboard(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    visit(page, viewer, "#/calls?tab=calls")
    settled(page)
    page.get_by_role("button", name="Show more").press("Enter")
    expect(rows(page).nth(50)).to_be_focused()
    page.keyboard.press("j")
    page.keyboard.press("j")
    page.keyboard.press("Shift+Tab")
    choice = page.locator(".pick input").nth(52)
    expect(choice).to_be_focused()
    expect(choice).to_have_accessible_name(
        f"Select: {rows(page).nth(52).locator('.row-title').inner_text()}"
    )
    page.keyboard.press("Space")
    expect(choice).to_be_checked()
    page.keyboard.press("Tab")
    page.keyboard.press("Enter")
    expect(page.locator("#panel")).to_be_visible()
    key = shown(page)[52]
    page.reload()
    expect(page.locator(".rows .open")).to_have_attribute("data-key", key)
    expect(page.locator(".rows .open input")).to_be_checked()
    page.keyboard.press("Escape")
    expect(rows(page).nth(52)).to_be_focused()
    expect(choice).to_be_checked()
    expect(page.locator(".rbar .ck")).to_have_text("1 selected")
    expect(page.get_by_role("button", name="Export 1 item", exact=True)).to_be_visible()
    selection_targets(page)
    quick_departure(page)


def quick_departure(page: Page) -> None:
    """Tab-like scrolling must leave history capacity for the very next shortcut."""
    address = page.url
    before = shown(page)
    # Deliver the scroll completions and g,s in one turn, independent of machine speed.
    # Count real History API writes, including the navigation, not synthetic events.
    writes, y = rows(page).evaluate_all("""rows => {
        let writes = 0;
        for (const name of ['replaceState', 'pushState']) {
            const original = history[name];
            history[name] = function(...args) {
                writes++;
                return original.apply(this, args);
            };
        }
        try {
            for (const row of rows.slice(53, 93)) {
                row.focus();
                row.scrollIntoView({block: 'center'});
                document.dispatchEvent(new Event('scrollend', {bubbles: true}));
            }
            const y = scrollY;
            for (const key of ['g', 's']) {
                document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {key, bubbles: true}));
            }
            return [writes, y];
        } finally {
            delete history.replaceState;
            delete history.pushState;
        }
    }""")
    assert y > 0
    assert writes <= 3, f"A single burst and departure used {writes} history writes"
    search = page.get_by_role("heading", level=1, name="Search")
    expect(search).to_be_visible()

    def back_to_calls() -> None:
        page.go_back()
        expect(page).to_have_url(address)
        expect(rows(page)).to_have_count(100)
        assert shown(page) == before
        expect(page.locator(".pick input").nth(52)).to_be_checked()
        expect(rows(page).nth(92)).to_be_focused()
        until(page, "y => Math.abs(scrollY - y) < 5", arg=y)

    page.reload()  # Lose the cached DOM. Back must now rebuild from the saved place.
    expect(search).to_be_visible()
    back_to_calls()
    page.go_forward()
    expect(search).to_be_visible()
    back_to_calls()
    native_departure(page, "forward", 71)
    page.go_forward()
    expect(search).to_be_visible()
    native_departure(page, "back", 37)
    page.go_back()
    expect(rows(page)).to_have_count(100)
    expect(page.locator(".pick input").nth(52)).to_be_checked()
    expect(rows(page).nth(71)).to_be_focused()


def native_departure(page: Page, direction: str, index: int) -> None:
    """Leave via browser history, then discard the cached list before returning."""
    settled(page)
    address = page.url
    before = shown(page)
    target = rows(page).nth(index)
    y = target.evaluate(
        """(row, direction) => {
            row.focus();
            row.scrollIntoView({block: 'center'});
            document.dispatchEvent(new Event('scrollend', {bubbles: true}));
            const y = scrollY;
            history[direction]();
            return y;
        }""",
        direction,
    )
    assert y > 0
    expect(page).not_to_have_url(address)
    settled(page)
    page.reload()
    settled(page)
    if direction == "forward":
        page.go_back()
    else:
        page.go_forward()
    expect(page).to_have_url(address)
    expect(rows(page)).to_have_count(len(before))
    assert shown(page) == before
    expect(target).to_be_focused()
    until(page, "y => Math.abs(scrollY - y) < 5", arg=y)


def selection_targets(page: Page) -> None:
    # Check even the rows scrolled behind the toolbar, without moving focus or the viewport.
    boxes = page.locator(".pick input")
    sizes = boxes.evaluate_all(
        "boxes => boxes.map(b => {const r = b.getBoundingClientRect(); return [r.width, r.height];})"
    )
    for size in sizes:
        assert min(size) >= 24, f"Undersized result checkbox: {size}"

    # A row can stop anywhere behind either bar. Leave half a minimum target
    # between a sticky control and the row coming into view below it.
    gap = page.locator("#top, .rbar").evaluate_all("""bars => Math.min(...bars.flatMap(bar => {
        const edge = bar.getBoundingClientRect().bottom;
        return [...bar.querySelectorAll('input, button, select, a[href]')]
            .flatMap(control => [...control.getClientRects()].map(rect => edge - rect.bottom));
    }))""")
    assert gap >= 12, f"Sticky controls crowd scrolling results: {gap}px clearance"

    # The first exposed row must accept hits on both the input and its surrounding label.
    miss = boxes.evaluate_all("""boxes => {
        const edge = document.querySelector('.rbar').getBoundingClientRect().bottom;
        const box = boxes.find(b => b.labels[0].getBoundingClientRect().top >= edge);
        for (const target of [box, box.labels[0]]) {
            const {left, right, top, bottom} = target.getBoundingClientRect();
            for (const x of [left + 1, right - 1]) for (const y of [top + 1, bottom - 1]) {
                const hit = document.elementFromPoint(x, y);
                if (hit === target) continue;
                const actual = hit ? hit.tagName + ' ' + (hit.dataset.name || hit.id || hit.className) : 'nothing';
                return `Expected ${target.tagName} at (${x}, ${y}), hit ${actual}`;
            }
        }
        return null;
    }""")
    assert miss is None, miss
