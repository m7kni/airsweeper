"""Inspect a live spectrum and the latest saved marks without a pointer or colour."""

import re

from playwright.sync_api import Locator, Page, expect

from tests.viewer.data import sweep
from tools.viewer import check_live
from tools.viewer.check_search import prepare, visit
from tools.viewer.run import Viewer

viewer_settings = check_live.viewer_settings

# Observe the real strokes on each canvas without substituting any drawing.
STROKES = """() => {
  const stroke = CanvasRenderingContext2D.prototype.stroke;
  window.liveStrokes = new WeakMap();
  CanvasRenderingContext2D.prototype.stroke = function (...args) {
    const colour = this.strokeStyle;
    if (colour === '#66baff' || colour === '#71ebbb') {
      const traces = liveStrokes.get(this.canvas) ?? {};
      traces[colour] = this.getLineDash();
      liveStrokes.set(this.canvas, traces);
    }
    return stroke.apply(this, args);
  };
}"""


def exercise(page: Page, viewer: Viewer, *, keys: bool) -> None:
    prepare(viewer)
    sweep.fill(viewer.pg)
    page.add_init_script(f"({STROKES})()")

    def press(control: Locator) -> None:
        if keys:
            viewer.tab_to(page, control)
            page.keyboard.press("Enter")
        else:
            control.click()

    with check_live.service() as peer:
        peer.a.update(state="listening", hz=100_125_000, mode="nfm")
        peer.b.update(state="listening", owner="live", hz=150_125_000, mode="nfm")
        visit(page, viewer, "#/live")
        figs = page.locator("#view figure")
        main = figs.first
        expect(main).to_be_visible()
        press(page.get_by_role("button", name="Show tuned radios together"))
        expect(figs).to_have_count(2)
        other = figs.nth(1)
        expect(other.get_by_text("Latest sweep: 2 marks", exact=False)).to_be_visible()
        gaps = []

        for fig, centre in ((main, 100), (other, 150)):
            canvas = fig.get_by_role("img", name="Live spectrum and waterfall")
            strokes = canvas.evaluate("node => liveStrokes.get(node)")
            assert strokes and "#66baff" in strokes and "#71ebbb" in strokes, strokes
            if strokes["#66baff"] or not strokes["#71ebbb"]:
                gaps.append("peak and mean must differ without colour")
            cursor = fig.get_by_role("slider", name="Spectrum cursor")
            if not cursor.count():
                gaps.append("spectrum cursor missing")
                continue
            expect(fig.get_by_text("Peak (solid)", exact=True)).to_be_visible()
            expect(fig.get_by_text("Mean (dashed)", exact=True)).to_be_visible()
            expect(fig.locator('[aria-live], [role="status"]')).to_have_count(0)
            viewer.tab_to(page, cursor)
            assert canvas.evaluate("node => getComputedStyle(node).outlineStyle") == "solid"
            expect(cursor).to_have_attribute(
                "aria-valuetext", f"{centre}.000 MHz · -10 dBFS peak · -15 dBFS mean"
            )
            page.keyboard.press("ArrowRight")
            # The invented row has adjacent bins of -10 and -110 at the centre.
            reading = f"{centre}.000977 MHz · -110 dBFS peak · -115 dBFS mean"
            expect(cursor).to_have_attribute("aria-valuetext", reading)
            expect(fig.get_by_text(reading, exact=True)).to_be_visible()
            page.keyboard.press("Home")
            expect(cursor).to_have_attribute(
                "aria-valuetext", re.compile(rf"^{centre - 1}\.0* MHz.*dBFS peak.*dBFS mean")
            )
            expect(cursor).to_be_focused()

        summary = other.get_by_text("Latest sweep marks", exact=True)
        if not summary.count():
            gaps.append("sweep marks must have a text list")
        assert not gaps, "; ".join(dict.fromkeys(gaps))
        marks = other.get_by_role("list", name="Latest sweep marks")
        expect(marks).to_be_hidden()
        press(summary)
        expect(marks.get_by_role("listitem")).to_have_text(
            ["150.000 MHz · EX pager", "150.025 MHz · EX mesh"]
        )
        assert peer.a["hz"] == 100_125_000 and peer.b["hz"] == 150_125_000

        # A newly selected radio starts at the centre and with the disclosure closed.
        press(page.get_by_role("button", name=re.compile("^B .*listening$")))
        summary = main.get_by_text("Latest sweep marks", exact=True)
        expect(summary).to_be_visible()
        cursor = main.get_by_role("slider", name="Spectrum cursor")
        viewer.tab_to(page, cursor)
        expect(cursor).to_have_attribute("aria-valuetext", re.compile(r"^150\.0* MHz"))
        expect(main.get_by_role("list", name="Latest sweep marks")).to_be_hidden()
        press(summary)
        expect(main.get_by_role("list", name="Latest sweep marks")).to_be_visible()
        press(page.get_by_role("button", name=re.compile("^A .*listening$")))
        expect(main.get_by_text("Latest sweep: 0 marks", exact=False)).to_be_visible()
        expect(main.get_by_text("EX pager", exact=False)).to_have_count(0)

        peer.off = True
        expect(main).to_be_hidden()


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=True)
