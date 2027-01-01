"""Change the header clock without changing the archive's instants."""

import re
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Page, expect

from tests.viewer.test_viewzones import RADIO, SUMMER, fixture
from tools.viewer.check_calls import load
from tools.viewer.check_search import prepare, visit
from tools.viewer.check_trunked_timeline import mount
from tools.viewer.run import Viewer

EDITS = True


def _shift(page: Page, viewer: Viewer, *, keys: bool) -> None:
    load(viewer, *fixture())
    prepare(viewer)
    visit(page, viewer, f"#/day?date={SUMMER}")
    clock = page.get_by_label("Times in")
    expect(clock).to_have_value("Europe/London")
    channels = page.get_by_role("table", name="Busiest channels")
    expect(channels).to_be_visible(timeout=30000)
    expect(channels.get_by_role("link")).to_have_attribute("href", re.compile("2025-07-06T23"))

    def change(to: str) -> None:
        if keys:
            clock.focus()
            page.keyboard.press("ArrowDown" if to == "UTC" else "ArrowUp")
            page.keyboard.press("Enter")
        else:
            clock.select_option(to)
        expect(clock).to_have_value(to)

    with page.expect_response(lambda reply: urlsplit(reply.url).path == "/api/v1/day") as response:
        change("UTC")
    assert response.value.json()["from"] == "2025-07-07T00:00:00.000000Z", (
        "Header change must move the Day boundary"
    )
    expect(page.get_by_text("No recording for this day.", exact=True)).to_be_visible()
    assert page.url.endswith(f"#/day?date={SUMMER}")

    identity = f"#/identity?id={RADIO}&from=2025-07-06T23:29:00Z&to=2025-07-07T00:00:00Z"
    visit(page, viewer, identity)
    expect(page.get_by_role("figure", name="Items by weekday and hour (UTC)")).to_be_visible()
    change("Europe/London")
    plot = page.get_by_role("figure", name="Items by weekday and hour (London)")
    expect(plot).to_be_visible()
    table = plot.get_by_text("Show as a table", exact=True)
    if keys:
        viewer.tab_to(page, table)
        page.keyboard.press("Enter")
    else:
        table.click()
    assert plot.locator("tbody tr").first.locator("td").first.inner_text() == "1"
    assert parse_qs(urlsplit(page.url).fragment.split("?")[1])["from"] == ["2025-07-06T23:29:00Z"]

    visit(page, viewer, "#/coverage?from=2025-07-06T23:29:00Z")
    hours = page.get_by_role("table", name="Searchable text by recording hour")
    expect(hours).to_be_visible()
    expect(page.get_by_label("Recording date", exact=False)).to_have_value(SUMMER)
    hour = hours.get_by_role("link").first
    expect(hour).to_contain_text("00:00:00 BST")
    expect(hour).to_have_attribute("href", re.compile("2025-07-06T23"))
    change("UTC")
    expect(page.get_by_label("Recording date", exact=False)).to_have_value("2025-07-06")
    expect(hour).to_contain_text("23:00:00 UTC")

    visit(page, viewer, "#/home")
    rows = [{"activity": "call", "t": "2025-07-06T23:30:00.500Z", "freq_hz": 450_000_000}]
    timeline = mount(page, rows)
    instant = timeline.locator("time").first
    expect(instant).to_contain_text("23:30:00.500 UTC")
    change("Europe/London")
    timeline = mount(page, rows)
    instant = timeline.locator("time").first
    expect(instant).to_contain_text("00:30:00.500 BST")
    expect(instant).to_have_attribute("datetime", "2025-07-06T23:30:00.500Z")


def check(page: Page, viewer: Viewer) -> None:
    _shift(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    _shift(page, viewer, keys=True)
