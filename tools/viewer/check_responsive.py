"""Check the real viewer with an open detail and with narrow screens and stacked bars."""

from __future__ import annotations

import os
from itertools import pairwise
from pathlib import Path

from playwright.sync_api import Locator, Page, expect

from tests.viewer.data import calls
from tools.viewer.check_calls import keys, load
from tools.viewer.check_edits import activate
from tools.viewer.check_player import tone, until
from tools.viewer.check_search import prepare, rows, settled, visit
from tools.viewer.run import Viewer

EDITS = True
SOUND = True
STACK = """() => {
  const height = name => parseFloat(document.documentElement.style.getPropertyValue(name));
  const [toast, exports, player, bottom, panel] =
    ["#toast", "#exports", "#player", "#bottom", "#panel"].map(one => document.querySelector(one));
  if (height("--player-height") !== player.offsetHeight) return null;
  if (height("--export-height") !== exports.offsetHeight) return null;
  return [toast, exports, player, bottom, panel].map(one => {
    const {left, top, right, bottom: end} = one.getBoundingClientRect();
    return [left, top, right, end];
  });
}"""


def exercise(page: Page, viewer: Viewer, keys_only: bool) -> None:
    load(viewer, *calls.recordings())
    call = keys(viewer)["ex-lamp-three.mp3"]
    prepare(viewer)
    assert viewer.audio
    tone(viewer.audio / "ex-lamp-three.mp3", 1)
    press = activate(page, viewer, keys_only)
    problems: list[str] = []

    def fit(ok: bool, problem: str) -> None:
        if not ok:
            problems.append(problem)

    def size(width: int, height: int = 900) -> None:
        page.set_viewport_size({"width": width, "height": height})

    def horizontal(name: str, inside: str = "#main") -> None:
        fit(
            page.locator(inside).evaluate_all(
                "nodes => nodes.length && nodes.every(n => n.scrollWidth <= n.clientWidth)"
            ),
            f"{name}: content clips or scrolls sideways",
        )
        fit(
            page.evaluate("document.documentElement.scrollWidth <= innerWidth"),
            f"{name}: the page scrolls sideways",
        )

    def box(one: Locator) -> tuple[float, float, float, float]:
        rect = one.bounding_box()
        assert rect, f"not rendered: {one}"
        return (rect["x"], rect["y"], rect["x"] + rect["width"], rect["y"] + rect["height"])

    def shot(name: str) -> None:
        if folder := os.getenv("RESPONSIVE_SHOTS"):
            path = Path(folder)
            path.mkdir(parents=True, exist_ok=True)
            page.screenshot(
                path=path / f"{viewer.theme}-{'keys' if keys_only else 'pointer'}-{name}.png"
            )

    panel = page.get_by_role("complementary", name="Details")
    for width in (1440, 1200):
        size(width)
        # The legacy scope still advertises hidden frames; the decoded scope never matches them.
        visit(page, viewer, "#/search?sort=newest")
        settled(page)
        routine = page.get_by_role("button", name="Show them")
        expect(routine).to_be_visible()
        press(rows(page).first)
        expect(panel.get_by_role("heading", level=2).first).to_be_visible()
        results = page.get_by_role("region", name="Results")
        fit(box(results)[2] <= box(panel)[0], f"Search at {width} px: details cover the results")
        horizontal(f"Search at {width} px", ".rbar .rline")
        page.evaluate("scrollTo(0, 0)")
        shot(f"search-{width}")

    size(375)
    visit(page, viewer, "#/home?night=2025-10-25")
    hours = page.get_by_role("figure", name="Records in each hour").get_by_role("link")
    expect(hours.first).to_be_visible()
    fit(
        hours.evaluate_all("links => links.every(a => a.getBoundingClientRect().width >= 24)"),
        "Home at 375 px: adjacent hour links are too narrow",
    )
    horizontal("Home at 375 px")
    shot("hours")
    visit(
        page,
        viewer,
        "#/analysis?from=2025-10-25T22:00Z&to=2025-10-26T02:00Z"
        "&secondFrom=2025-10-25T22:00Z&secondTo=2025-10-26T02:00Z&type=pocsag",
    )
    until(page, "() => document.querySelectorAll('.period:has(table)').length === 2")
    horizontal("Analysis controls at 375 px", ".periods")
    horizontal("Analysis tables at 375 px", ".period")
    periods = page.locator(".period")
    fit(box(periods.first)[3] <= box(periods.last)[1], "Analysis at 375 px: periods do not stack")
    shot("analysis-controls")
    periods.first.scroll_into_view_if_needed()
    shot("analysis-results")

    visit(page, viewer, "#/rules?tab=new&type=pocsag&check=failed")
    for name, text in (("Rule name", "Evening review"), ("Tag to apply", "Review")):
        field = page.get_by_role("textbox", name=name)
        if keys_only:
            field.wait_for()
            viewer.tab_to(page, field)
            page.keyboard.type(text)
        else:
            field.fill(text)
    press(page.get_by_role("button", name="Preview", exact=True))
    preview = page.get_by_role("heading", name="Preview · Evening review v1")
    expect(preview).to_be_visible(timeout=15_000)
    horizontal("Rules at 375 px", ".rule-layout, .rule-editor, .rule-preview")
    save = page.get_by_role("button", name="Save rule")
    fit(box(save)[3] <= box(preview)[1], "Rules at 375 px: preview does not follow the editor")
    page.evaluate("scrollTo(0, 0)")
    shot("rules")

    visit(page, viewer, "#/calls")
    settled(page)
    filter_toggle = page.get_by_text("Filters", exact=True)
    status = page.get_by_role("combobox", name="Status", exact=True)
    fit(not status.is_visible(), "Calls at 375 px: filters start expanded")
    if filter_toggle.is_visible():
        press(filter_toggle)
        expect(status).to_be_visible()
        horizontal("Calls filters at 375 px")
        press(filter_toggle)
        expect(status).to_be_hidden()
    else:
        problems.append("Calls at 375 px: no filter disclosure")
    page.evaluate("scrollTo(0, 0)")
    shot("calls")

    # Start a real export, then add a call to the player without starting playback.
    visit(page, viewer, "#/search?type=pocsag&check=failed")
    settled(page)
    press(page.get_by_role("button", name="Export 15 matches"))
    press(page.get_by_role("dialog").get_by_role("button", name="Export", exact=True))
    exports = page.get_by_role("region", name="Exports")
    expect(exports.get_by_role("button", name="Download")).to_be_visible(timeout=20_000)
    page.goto(viewer.url + f"#/calls?item={call}")
    press(panel.get_by_role("button", name="Add to queue", exact=True))
    expect(page.locator("#toast")).to_contain_text("Added 1 call to the queue")
    for width in (375, 640):
        size(width, 750)
        # The player can grow at any moment, and a ResizeObserver publishes each height a frame
        # later. Read every box at once, when both heights are current.
        *stack, details = until(page, STACK)
        bars = list(zip(("toast", "exports", "player", "bottom links"), stack, strict=True))
        for name, (left, top, right, end) in bars:
            fit(
                0 <= left < right <= width and 0 <= top < end <= 750,
                f"Mobile at {width} px: {name} clips at the viewport edge",
            )
        for (upper, a), (lower, b) in pairwise(bars):
            fit(a[3] <= b[1], f"Mobile at {width} px: {upper} overlaps {lower}")
        fit(
            details[3] <= bars[2][1][1],
            f"Mobile at {width} px: the details extend behind the player",
        )
        fit(
            details[3] <= bars[0][1][1],
            f"Mobile at {width} px: the details overlap the stacked notices or exports",
        )
        fit(
            panel.get_by_role("button", name="Close details").evaluate("""button => {
                const {left, top, width, height} = button.getBoundingClientRect();
                return button.contains(document.elementFromPoint(left + width / 2, top + height / 2));
            }"""),
            f"Mobile at {width} px: the Details close button is covered",
        )
        shot(f"stack-{width}")

    if keys_only:
        page.keyboard.press("Escape")
    else:
        press(panel.get_by_role("button", name="Close details"))
    expect(panel).to_be_hidden()
    # Leave enough of a row below the header to show the whole selection target.
    pick = page.locator("#view .rows .pick input").nth(5)
    pick.evaluate("""box => {
        const header = document.querySelector('#top').getBoundingClientRect();
        window.scrollBy(0, box.getBoundingClientRect().top - header.bottom + 6);
    }""")
    fit(
        box(pick)[1] >= box(page.locator("#top"))[3],
        "Mobile: the header covers a selection box with room to show it",
    )
    page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
    fit(
        box(page.locator("#view .foot"))[3] <= box(exports)[1],
        "Mobile: the last results sit behind exports",
    )

    assert not problems, "Responsive layout:\n" + "\n".join(problems)


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, True)
