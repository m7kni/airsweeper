"""Check WCAG text and state contrast on the viewer's real controls and results."""

import os
from io import BytesIO
from pathlib import Path

from PIL import Image
from playwright.sync_api import Locator, Page

from tools.viewer.check_chart_contrast import contrast, luminance
from tools.viewer.check_edits import activate
from tools.viewer.check_messages import PAGERS
from tools.viewer.check_player import until
from tools.viewer.check_search import HOLD, HOLD_THESE, rows, settled, visit
from tools.viewer.check_suggestions import start
from tools.viewer.run import Viewer

# The two fills let the browser resolve CSS colours and composite the placeholder's opacity.
PLACEHOLDER = """input => {
  if (!input.matches(':placeholder-shown')) throw new Error('expected a visible placeholder');
  const paint = document.createElement('canvas').getContext('2d', {willReadFrequently: true});
  paint.fillStyle = getComputedStyle(input).backgroundColor;
  paint.fillRect(0, 0, 1, 1);
  const pixel = () => Array.from(paint.getImageData(0, 0, 1, 1).data);
  const background = pixel();
  const hint = getComputedStyle(input, '::placeholder');
  paint.globalAlpha = Number(hint.opacity);
  paint.fillStyle = hint.color;
  paint.fillRect(0, 0, 1, 1);
  return [pixel(), background];
}"""


def edge(node: Locator, *, top: bool = False, outside: int = 0) -> list[list[float]]:
    """Read the edge and nearby fill from painted pixels, not a CSS declaration."""
    if outside:
        # Clip the viewport, not the tall results section, so the sticky bar does not move.
        box = node.bounding_box()
        assert box and box["y"] >= outside
        pixels = node.page.screenshot(
            scale="css",
            clip={
                "x": round(box["x"] + box["width"] / 2) - 10,
                "y": round(box["y"]) - outside,
                "width": 20,
                "height": 8 + outside,
            },
        )
    else:
        pixels = node.screenshot(scale="css")
    with Image.open(BytesIO(pixels)) as shot:
        border = shot.convert("RGBA")
        middle = border.width // 2 if top else border.height // 6
        # Several parallel traces keep the dashed busy cue from falling entirely in a gap.
        points = range(20) if outside else range(middle, middle + (20 if top else 1))
        return [
            [
                luminance(list(border.getpixel((p, i) if top else (i, p))))
                for i in range(8 + outside)
            ]
            for p in points
        ]


def cue(before: list[list[float]], after: list[list[float]]) -> float:
    # The cue must stand out from both its own fill and the same edge in the inactive state.
    return max(
        min(contrast(paint, active[-1]), contrast(paint, old))
        for plain, active in zip(before, after, strict=True)
        for paint, old in zip(active[:-1], plain[:-1], strict=True)
    )


def capture(page: Page, viewer: Viewer, keys: bool, name: str) -> None:
    if not keys and (directory := os.getenv("PALETTE_SHOTS")):
        page.screenshot(path=Path(directory) / f"{viewer.theme}-{name}.png", full_page=True)


def exercise(page: Page, viewer: Viewer, keys: bool) -> None:
    start(viewer)
    press = activate(page, viewer, keys)
    faults = []

    def measure(label: str, ratio: float, minimum: float = 3) -> None:
        line = f"{viewer.theme} {label}: {ratio:.2f}:1 (need {minimum:g}:1)"
        print(line, flush=True)
        if ratio < minimum:
            faults.append(line)

    def clear_focus() -> None:
        # Measure the persistent state, not the focus ring on the last control used.
        page.evaluate("document.activeElement.blur()")
        page.evaluate("window.scrollTo(0, 0)")

    def open_row(row: Locator, name: str) -> None:
        target = row.locator("td").first if name == "table" else row
        before = edge(target)
        press(row.locator("[data-open]"))
        until(page, "document.querySelector('#view .open [data-open]') !== null")
        clear_focus()
        after = edge(target)
        if mode == "normal":
            wash = contrast(before[0][-1], after[0][-1])
            print(f"{viewer.theme} {name} row wash alone: {wash:.2f}:1", flush=True)
        measure(f"{mode} open {name} row", cue(before, after))
        if not keys and mode == "normal" and name == "list":
            main = row.locator("[data-open]")
            main.hover()
            fill = edge(main)[0][-1]
            text = main.locator(".row-sub").evaluate("""node => {
                const ctx = document.createElement("canvas").getContext("2d");
                ctx.fillStyle = getComputedStyle(node).color;
                ctx.fillRect(0, 0, 1, 1);
                return Array.from(ctx.getImageData(0, 0, 1, 1).data);
            }""")
            measure("text on hovered open result", contrast(luminance(text), fill), 4.5)
        capture(page, viewer, keys, f"{mode}-{name}")

    for mode in ("normal", "forced"):
        if mode == "forced":
            page.add_init_script(HOLD)
        page.emulate_media(forced_colors="active" if mode == "forced" else "none")
        visit(page, viewer)
        settled(page)
        if mode == "normal":
            for label, selector in (("global", "#topq"), ("search", "#q")):
                hint, fill = page.locator(selector).evaluate(PLACEHOLDER)
                measure(f"{label} placeholder", contrast(luminance(hint), luminance(fill)), 4.5)
        else:
            assert page.evaluate("matchMedia('(forced-colors: active)').matches")
            for nav in ("#side", "#bottom"):
                if nav == "#bottom":
                    page.set_viewport_size({"width": 390, "height": 844})
                active = page.locator(f"{nav} a[aria-current=page]")
                inactive = page.locator(f"{nav} a:not([aria-current])").first
                measure(
                    f"forced {'side' if nav == '#side' else 'bottom'} navigation",
                    cue(edge(inactive), edge(active)),
                )
                if nav == "#bottom":
                    capture(page, viewer, keys, "forced-mobile")
            page.set_viewport_size({"width": 1440, "height": 900})
            exact = page.get_by_role("button", name="Exact", exact=True)
            fuzzy = page.get_by_role("button", name="Fuzzy", exact=True, pressed=False)
            selected = edge(exact, top=True)

            section = page.locator("#view .split > section")
            clear_focus()
            before = edge(section, top=True, outside=3)
            page.evaluate(HOLD_THESE, ["page"])
            try:
                press(fuzzy)
                until(
                    page,
                    "Boolean(document.querySelector('#view .split > section[aria-busy=true]'))",
                )
                clear_focus()
                measure("forced busy", cue(before, edge(section, top=True, outside=3)))
                capture(page, viewer, keys, "forced-busy")
            finally:
                page.evaluate("window.letGo('go')")
            until(
                page,
                "location.hash.includes('mode=fuzzy') && document.querySelector('.seg [aria-pressed=true]')?.textContent === 'Fuzzy'",
            )
            clear_focus()
            measure("forced match selection", cue(edge(exact, top=True), selected))
            visit(page, viewer)
            settled(page)
        open_row(rows(page).first.locator(".."), "list")

        visit(page, viewer, PAGERS)
        settled(page)
        open_row(
            page.get_by_role("table", name="Messages", exact=True).locator("tbody tr").first,
            "table",
        )

    visit(page, viewer, "#/tags?tab=names")
    queue = page.get_by_role("list", name="Open suggestions")
    selected = queue.get_by_role("button", pressed=True)
    inactive = queue.get_by_role("button", pressed=False).first
    unfocused = edge(selected)
    measure("forced review selection", cue(edge(inactive), unfocused))
    capture(page, viewer, keys, "forced-review")
    viewer.tab_to(page, selected)
    measure("forced selected focus", cue(unfocused, edge(selected)))
    capture(page, viewer, keys, "forced-review-focus")
    assert not faults, "palette contrast below minimum:\n" + "\n".join(faults)


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, True)
