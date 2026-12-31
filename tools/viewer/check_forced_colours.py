"""Check that Windows High Contrast keeps viewer state cues visible."""

from datetime import UTC, datetime
from io import BytesIO
from urllib.parse import urlencode

from PIL import Image
from playwright.sync_api import Locator, Page, expect

from tests.viewer.data import TRUNKED, Recording
from tests.viewer.data.positions import MODE
from tools.viewer.check_calls import load
from tools.viewer.check_chart_contrast import contrast, luminance
from tools.viewer.check_edits import activate
from tools.viewer.check_search import prepare, visit
from tools.viewer.run import Viewer


def clip(node: Locator, x: int, y: int, width: int, height: int) -> dict[str, float]:
    """Place a sample relative to the centre of the cue's top edge."""
    box = node.bounding_box()
    assert box
    return {
        "x": round(box["x"] + box["width"] / 2) + x,
        "y": round(box["y"]) + y,
        "width": width,
        "height": height,
    }


def paint(page: Page, area: dict[str, float]) -> list[float]:
    with Image.open(BytesIO(page.screenshot(scale="css", clip=area))) as shot:
        return [luminance(list(pixel)) for pixel in shot.convert("RGBA").get_flattened_data()]


def exercise(page: Page, viewer: Viewer, keys: bool) -> None:
    page.emulate_media(forced_colors="active")
    press = activate(page, viewer, keys)
    faults: list[str] = []

    def measure(label: str, before: list[float], after: list[float]) -> None:
        ratio = max(contrast(a, b) for a, b in zip(before, after, strict=True))
        message = f"{label}: {ratio:.2f}:1 (need 3:1)"
        print(f"{viewer.theme} {message}", flush=True)
        if ratio < 3:
            faults.append(message)

    visit(page, viewer, "#/live")
    assert page.evaluate("matchMedia('(forced-colors: active)').matches")
    sidebar = page.get_by_role("navigation", name="Main")
    audio = page.locator("#view audio")
    dot = sidebar.get_by_role("img", name="Playing")
    for name in ("expanded", "collapsed"):
        # Play only the media event, like check_frame: no radio or sound device.
        audio.dispatch_event("playing")
        dot.scroll_into_view_if_needed()
        expect(dot).to_be_in_viewport(ratio=1)
        # In the rail, the dot sits against the current link's outline. Sample
        # the half away from that outline, not the pixels covered up by the dot.
        area = clip(dot, -3, 4, 3, 3)
        playing = paint(page, area)
        audio.dispatch_event("pause")
        expect(dot).to_be_hidden()
        measure(f"Live playing dot ({name})", paint(page, area), playing)
        press(
            sidebar.get_by_role(
                "button", name="Collapse sidebar" if name == "expanded" else "Expand sidebar"
            )
        )

    rec = Recording("colour-cues", "EX-Colour", datetime(2025, 2, 1, tzinfo=UTC), TRUNKED)
    # Two separate clusters of coincident reports from the same invented station.
    for second, offset in enumerate((0, 0, 10, 10, 10), 1):
        rec.add(
            "positions",
            MODE,
            second,
            passed=True,
            check="example",
            decoded={"source": "EX-Colour"},
            latitude=offset / 1000,
            longitude=offset / 1000,
            altitude_m=second * 10,
        )
    load(viewer, rec)
    prepare(viewer)
    query = urlencode({"receiver": "EX-Colour", "station": "dmr-radio::EX-Colour"})
    visit(page, viewer, "#/map?" + query)
    grid = page.get_by_role("region", name="Position grid", exact=False)
    old = grid.get_by_role("button", name="Show 2 nearby reports")
    new = grid.get_by_role("button", name="Show 3 nearby reports")
    new.scroll_into_view_if_needed()
    area = clip(new, -6, -6, 12, 6)
    plain = paint(page, area)
    if old.get_attribute("aria-current") != "true" or new.get_attribute("aria-current") is not None:
        faults.append("Map did not mark the first cluster current")
    next_point = page.get_by_role("button", name="Next point")
    press(next_point)
    press(next_point)
    expect(page.get_by_role("status").filter(has_text="Point 3 of 5")).to_be_visible()
    new.scroll_into_view_if_needed()
    area = clip(new, -6, -6, 12, 6)
    selected = paint(page, area)
    measure("selected map cluster", plain, selected)
    if new.get_attribute("aria-current") != "true" or old.get_attribute("aria-current") is not None:
        faults.append("Map selection did not move to the current cluster")
    viewer.tab_to(page, new)
    page.keyboard.press("Escape")  # The report tooltip is not the focus cue.
    measure("focused selected map cluster", selected, paint(page, clip(new, -6, -6, 12, 6)))

    chart = page.get_by_role("slider", name="Height", exact=False)
    chart.scroll_into_view_if_needed()
    viewer.tab_to(page, chart)
    page.keyboard.press("ArrowRight")  # Move off the end of the plot before taking the sample.
    page.keyboard.press("Escape")  # The clamped tooltip may overlap the line on this small plot.
    cross = chart.locator(".cross")
    marker = chart.locator(".dotm")
    line_area = clip(cross, -2, 4, 5, 8)
    # Sample the round point to the side of the vertical line, not the line itself.
    point_area = clip(marker, 2, 6, 4, 4)
    line, point = paint(page, line_area), paint(page, point_area)
    chart.evaluate("node => node.blur()")  # Keep the viewport fixed for the inactive sample.
    expect(marker).to_be_hidden()
    measure("chart cursor line", paint(page, line_area), line)
    measure("chart cursor point", paint(page, point_area), point)

    replay = page.get_by_role("slider", name="Replay time")
    viewer.tab_to(page, replay)
    page.keyboard.press("Home")
    expect(new).to_be_hidden()
    if grid.locator("button[hidden][aria-current]").count():
        faults.append("Map selection remained on a hidden marker")
    assert not faults, "forced-colours state cues failed:\n" + "\n".join(faults)


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, True)
