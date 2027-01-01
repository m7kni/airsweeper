"""Change the header clock without changing the archive's instants."""

import csv
import json
import re
from io import StringIO
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Locator, Page, expect

from tests.viewer.test_viewzones import RADIO, SUMMER, fixture
from tools.viewer.check_calls import load
from tools.viewer.check_edits import activate
from tools.viewer.check_search import prepare, visit
from tools.viewer.check_table_downloads import download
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
            viewer.tab_to(page, clock)
            page.keyboard.press("Space")
            page.keyboard.press("Home")
            if to == "UTC":
                page.keyboard.press("ArrowDown")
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

    follow = page.request.post(
        viewer.url + "api/v1/follows",
        headers={"Origin": viewer.url.rstrip("/")},
        data={
            "name": "Example clock",
            "filter": {
                "identities": [{"id": RADIO}],
                "from": "2025-07-06T23:29:00Z",
                "to": "2025-07-07T00:00:00Z",
            },
        },
    )
    assert follow.status == 201, follow.text()
    visit(page, viewer, "#/following?id=" + follow.json()["id"])
    expect(page.get_by_role("heading", name="Last seven days (UTC)")).to_be_visible()
    expect(page.get_by_text("23:30:00 UTC", exact=False).first).to_be_visible()
    change("Europe/London")
    expect(page.get_by_role("heading", name="Last seven days (London)")).to_be_visible()
    expect(page.get_by_text("00:30:00 BST", exact=False).first).to_be_visible()

    visit(page, viewer, "#/home")
    home_ready = page.get_by_role("link", name="Daily summary", exact=True)
    expect(home_ready).to_be_visible()

    def change_on_home(to: str) -> None:
        # Reset clears Home while it fetches the latest night in the new zone.
        # Wait for its replacement view before mounting over it.
        change(to)
        expect(home_ready).to_be_visible()

    change_on_home("UTC")
    rows = [{"activity": "call", "t": "2025-07-06T23:30:00.500Z", "freq_hz": 450_000_000}]
    timeline = mount(page, rows)
    instant = timeline.locator("time").first
    expect(instant).to_contain_text("23:30:00.500 UTC")
    pointer = _slice(page)
    expect(pointer).to_contain_text("2025-07-06T23:30:00.000Z")
    expect(pointer).not_to_contain_text("BST")
    change_on_home("Europe/London")
    timeline = mount(page, rows)
    instant = timeline.locator("time").first
    expect(instant).to_contain_text("00:30:00.500 BST")
    expect(instant).to_have_attribute("datetime", "2025-07-06T23:30:00.500Z")

    press = activate(page, viewer, keys)
    press(timeline.get_by_text("Timeline as a table", exact=True))
    events = timeline.get_by_role("table", name="Timeline events")
    expect(events.get_by_role("columnheader", name="Start (London)", exact=True)).to_be_visible()
    expect(events.get_by_role("cell").first).to_contain_text("00:30:00.500 BST")
    controls = timeline.get_by_role("group", name="Export timeline events")
    expected = {
        "start": "2025-07-06T23:30:00.500Z",
        "freq_hz": 450_000_000,
        "slot": None,
        "activity": "Call",
        "seconds": None,
    }
    for kind in ("JSON", "CSV"):
        content = download(
            page,
            press,
            controls.get_by_role("button", name=f"Export {kind}"),
            f"trunked-timeline-events.{kind.lower()}",
        )
        if kind == "JSON":
            assert json.loads(content) == [expected]
        else:
            records = csv.DictReader(StringIO(content))
            assert records.fieldnames == list(expected)
            assert list(records) == [
                {key: "" if value is None else str(value) for key, value in expected.items()}
            ]

    pointer = _slice(page)
    expect(pointer).to_contain_text("00:30:00 BST · 2025-07-06T23:30:00.000Z")


def _slice(page: Page) -> Locator:
    page.evaluate("""async () => {
      const { spectrumSlice } = await import('/core/spectrum-slice.js');
      const slice = spectrumSlice('2025-07-06T23:30:00Z');
      const about = { low_hz: 450000000, bin_hz: 10, first_row_second: 0,
        row_seconds: 1, level_low: -100, level_step: 1, rows: 1, columns: 1 };
      slice.draw({ f0: 449999995, f1: 450000005, t0: 0, t1: 1 },
        [{ bytes: new Uint8Array([10]), about }],
        { palette: 'Grey', floor: -100, ceiling: -30, contrast: 1 });
      slice.point(500, 0);
      document.querySelector('#view > div').replaceChildren(slice.element);
    }""")
    return page.get_by_role("group", name="Pointer reading")


def check(page: Page, viewer: Viewer) -> None:
    _shift(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    _shift(page, viewer, keys=True)
