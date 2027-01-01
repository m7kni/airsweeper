"""Drive the Home briefing against the invented evening in the real viewer."""

from playwright.sync_api import Page, expect

from tools.viewer.check_search import prepare
from tools.viewer.run import Viewer

HOME = "#/home?night=2025-10-25"


def axes(page: Page) -> None:
    chart = page.get_by_role("figure", name="Records in each hour")
    expect(chart).to_be_visible()
    for width in (1440, 375):
        page.set_viewport_size({"width": width, "height": 900})
        measured = chart.evaluate("""chart => {
            const box = name => chart.querySelector(name).getBoundingClientRect();
            const text = name => {
                const range = document.createRange();
                range.selectNodeContents(chart.querySelector(name));
                return range.getBoundingClientRect();
            };
            const x = box('.xax'), plot = box('.plot');
            const zero = text('.yax span:last-child'), first = text('.xax span:first-child');
            return {
                offset: x.left - plot.left, rightOffset: x.right - plot.right,
                overlap: zero.right > first.left && zero.bottom > first.top && first.bottom > zero.top,
            };
        }""")
        assert (
            abs(measured["offset"]) <= 1
            and abs(measured["rightOffset"]) <= 1
            and not measured["overlap"]
        ), f"Column X-axis must sit under the plot without overlapping zero: {width}px {measured}"


def check(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    # A wide Y-axis label exposes an offset hidden by the small counts in the demo.
    changed = viewer.pg.execute("UPDATE recording_activity SET events=12000 WHERE kind='call'")
    assert changed.rowcount > 0
    page.goto(viewer.url + HOME)
    axes(page)


keyboard = check  # Measuring the chart does not need pointer input.
