"""Map and List against the real API. The runner fails on any request to another site."""

import re
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import Locator, Page, expect

from tests.viewer.data import positions as made
from tools.viewer.check_search import prepare, rows
from tools.viewer.run import Viewer

_FILTERS = {
    "q": f"type:{made.MODE}", "has": "position", "from": made.START,
    "to": made.END, "receiver": made.RECEIVER,
}  # fmt: skip


def _start(page: Page, viewer: Viewer) -> Locator:
    with TemporaryDirectory() as folder:
        made.load(viewer.pg, Path(folder))
    prepare(viewer)
    page.goto(viewer.url + "#/search?" + urlencode(_FILTERS))
    expect(rows(page)).to_have_count(7)
    return page.get_by_role("button", name="Map", exact=True)


def _kept(page: Page) -> None:
    parts = parse_qs(urlsplit(page.url).fragment.partition("?")[2])
    assert all(parts[k] == [v] for k, v in _FILTERS.items()), parts


def _open(page: Page, run, opener: Locator, viewer: Viewer) -> None:
    with page.expect_response(
        lambda r: r.ok and re.fullmatch(r"/api/v1/items/[0-9a-f]{64}", urlsplit(r.url).path)
    ) as found:
        run(opener)
    item = found.value.json()
    assert item["recording"] in {
        uid.hex
        for (uid,) in viewer.pg.execute(
            "SELECT uid FROM recording WHERE radio=%s", (made.RECEIVER,)
        )
    }
    parts = parse_qs(urlsplit(page.url).fragment.partition("?")[2])
    assert parts["item"] == [item["key"]] and parts["rec"] == [item["recording"]]
    expect(page.get_by_role("complementary", name="Details")).to_be_visible()


def check(page: Page, viewer: Viewer) -> None:
    _start(page, viewer).click()
    _kept(page)
    grid = page.get_by_role("region", name=re.compile("^Position grid"))
    dots = grid.get_by_role("button", name=re.compile("^Open point:"))
    unknown = grid.get_by_role("button", name=re.compile("^Open point: Unknown sender"))
    expect(dots).to_have_count(7)
    expect(unknown).to_have_count(2)
    # Two line segments, each for one sender. Neither draws across the gap or the unknowns.
    lines = grid.locator("svg line")
    expect(lines).to_have_count(2)
    assert (
        lines.evaluate_all("nodes => new Set(nodes.map(n => getComputedStyle(n).stroke)).size") == 2
    )
    for label in (made.A, made.B):
        expect(page.get_by_role("link", name=f"{label} on dmr-radio")).to_be_visible()
    expect(page.get_by_text(re.compile("Trails stop at gaps over 6 hours"))).to_contain_text(
        "1 gap"
    )
    _open(page, lambda node: node.click(), unknown.first, viewer)
    page.get_by_role("button", name="Close details").click()

    station = page.get_by_label("Station on this page")
    station.select_option(f"dmr-radio::{made.B}")
    expect(dots).to_have_count(2)
    expect(unknown).to_have_count(0)
    # The smaller extent is fit again to the stage, not drawn at the original coordinates.
    xs = dots.evaluate_all("nodes => nodes.map(n => parseFloat(n.style.left))")
    assert max(xs) - min(xs) > 45
    step = page.get_by_role("button", name="Next point")
    heard = page.get_by_role("status").filter(has_text="Point ")
    expect(heard).to_contain_text("Point 1 of 2")
    earlier = heard.inner_text()
    step.click()
    expect(heard).to_contain_text("Point 2 of 2")
    assert earlier.rsplit(": ", 1)[1] < heard.inner_text().rsplit(": ", 1)[1]
    expect(step).to_be_disabled()
    page.get_by_role("link", name="List", exact=True).click()
    _kept(page)
    expect(page.get_by_role("table", name="Position reports").locator("tbody tr")).to_have_count(2)
    expect(station).to_have_value(f"dmr-radio::{made.B}")
    page.get_by_role("navigation", name="Position view").get_by_role("link", name="Map").click()
    _kept(page)
    station.select_option("")
    expect(dots).to_have_count(7)


def keyboard(page: Page, viewer: Viewer) -> None:
    button = _start(page, viewer)

    def enter(node: Locator) -> None:
        viewer.tab_to(page, node)
        page.keyboard.press("Enter")

    enter(button)
    _kept(page)
    enter(page.get_by_role("link", name="List", exact=True))
    _kept(page)
    table = page.get_by_role("table", name="Position reports")
    expect(table.get_by_role("row")).to_have_count(8)
    expect(table.get_by_text("Handset location", exact=True)).to_have_count(7)
    expect(table.get_by_text("unknown", exact=True)).to_have_count(18)
    enter(table.get_by_role("link", name="Height"))
    expect(table.get_by_role("columnheader", name="Height")).to_have_attribute(
        "aria-sort", "ascending"
    )
    expect(table.locator("tbody tr").first.get_by_text("0 m", exact=True)).to_be_visible()
    _open(page, enter, table.get_by_role("button").first, viewer)
    enter(page.get_by_role("button", name="Close details"))
    expect(table).to_be_visible()
