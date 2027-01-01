"""Invented device counts, reading links and packet filters through the real browser and API."""

from __future__ import annotations

import csv
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import Locator, Page, expect

from tests.viewer.data import devices, sweep
from tools.viewer.check_player import until
from tools.viewer.check_search import count, prepare, rows
from tools.viewer.run import Viewer

SPARSE = "Sensor (example) · EX-Sparse"


def _open(page: Page, viewer: Viewer, screen: str, **filters: str) -> None:
    page.goto(f"{viewer.url}#/{screen}?{urlencode(filters)}")


def _prepare(viewer: Viewer) -> None:
    with TemporaryDirectory() as folder:
        devices.fill(viewer.pg, Path(folder), devices.tyres(), *devices.meter_history())
    prepare(viewer)  # the item panel also reads the migrated identity tables


def _shot(page: Page, viewer: Viewer, name: str) -> None:
    """Keep intermediate desktop screens alongside the runner's final packet screenshot."""
    if folder := os.getenv("DEVICE_CHECK_SHOTS"):
        where = Path(folder)
        where.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=where / f"{name}-{viewer.theme}.png", full_page=True)


def _chart(page: Page, unit: str) -> Locator:
    return page.get_by_role("figure", name=f"temperature ({unit})", exact=True)


def _opened(page: Page, href: str, device: str) -> None:
    expect(page.locator("#panel").get_by_role("heading", name=device, exact=True)).to_be_visible()
    expected = parse_qs(urlsplit(href).fragment.partition("?")[2])
    got = parse_qs(urlsplit(page.url).fragment.partition("?")[2])
    assert got["item"] == expected["item"] and len(got["item"][0]) == 64
    assert got["rec"] == expected["rec"] and len(got["rec"][0]) == 32


def _tyres(page: Page, viewer: Viewer) -> None:
    query = "type:sensor-rtl433 routine:yes from:2026-02-06T00:00Z"
    _open(page, viewer, "search", q=query)
    expect(count(page)).to_have_text("3 items")
    lone = rows(page).filter(has_text="Unconfirmed sensor report")
    expect(lone).to_be_visible()
    lone.click()
    panel = page.locator("#panel")
    expect(panel.get_by_role("heading", name="Unconfirmed sensor report")).to_be_visible()
    _shot(page, viewer, "tyres-all")
    panel.get_by_role("link", name="See the signal").click()
    until(page, "() => document.querySelector('.wb-items')?.innerText.includes('Unconfirmed')")
    page.locator(".wb-items").scroll_into_view_if_needed()
    _shot(page, viewer, "tyres-workbench")
    _open(page, viewer, "search", q=query + " check:passed")
    expect(count(page)).to_have_text("2 items")
    expect(rows(page).filter(has_text="EX-Wheel")).to_have_count(2)
    expect(lone).to_have_count(0)
    _shot(page, viewer, "tyres-passed")
    sweep.fill(viewer.pg)
    _open(page, viewer, "sweep")
    page.get_by_label("Exact frequency in MHz").fill("433")
    page.get_by_role("button", name="Look up").click()
    events = page.get_by_role("table", name="Individual events")
    expect(events.get_by_text("Unconfirmed", exact=True)).to_be_visible()
    events.scroll_into_view_if_needed()
    _shot(page, viewer, "tyres-events")


def _csv(page: Page) -> list[list[str]]:
    with page.expect_download() as download:
        page.get_by_role("button", name="Download series CSV").click()
    with download.value.path().open(encoding="utf-8", newline="") as stream:
        return list(csv.reader(stream))


def _history(page: Page, viewer: Viewer) -> None:
    options = {"tab": "meters", "to": "2026-02-01T10:00:00Z"}
    _open(page, viewer, "devices", **options)
    counter = page.get_by_role("listitem").filter(has_text="EX-Counter")
    expect(counter).to_be_visible()
    _shot(page, viewer, "meter-history-list")
    counter.get_by_role("link", name=re.compile("EX-Counter")).click()
    expect(page.get_by_role("figure", name="energy (Wh)", exact=True)).to_be_visible()
    _shot(page, viewer, "meter-history-raw")

    response = page.request.get(
        viewer.url + "api/v1/devices", params={**options, "device": devices.COUNTER}
    )
    assert response.ok, response.status
    [report] = response.json()["devices"]
    assert report.get("battery_low") is True, "Devices API did not report the latest low battery"
    expect(page.get_by_text("Low battery", exact=True)).to_be_visible()
    expect(page.get_by_text("Stale heartbeat", exact=True)).to_be_visible()
    expect(page.get_by_text("New in range", exact=True)).to_have_count(0)

    header = ["name", "unit", "time_utc", "until_utc", "minimum", "maximum", "samples"]
    raw = _csv(page)
    assert raw[0] == header
    assert [row[4:] for row in raw[1:] if row[0] == "energy"] == [
        [str(value), str(value), "1"] for value in (0, 2, 5, 1, 2, 2, 9, 13, 15)
    ]
    volumes = [row for row in raw[1:] if row[0] == "volume"]
    assert sum(int(row[-1]) for row in volumes) == 241
    assert volumes[0][4] == "0" and volumes[-1][5] == "240"
    assert all(row[1] == "L" and row[2] < row[3] for row in volumes)

    mode = page.get_by_label("Cumulative meter")
    mode.select_option("delta")
    chart = page.get_by_role("figure", name="energy (Wh)", exact=True)
    chart.get_by_text("Show as a table", exact=True).click()
    expect(chart.get_by_role("link")).to_have_text(["2 Wh", "3 Wh", "1 Wh", "0 Wh", "4 Wh", "2 Wh"])
    expect(chart.locator(".plot svg path")).to_have_attribute(
        "d", re.compile(r"^(M[^ML]+L[^ML]+){3}$")
    )
    _shot(page, viewer, "meter-history-delta")

    mode.select_option("rate")
    chart = page.get_by_role("figure", name="energy (Wh/h)", exact=True)
    chart.get_by_text("Show as a table", exact=True).click()
    expect(chart.get_by_role("link")).to_have_text(
        ["120 Wh/h", "90 Wh/h", "60 Wh/h", "0 Wh/h", "240 Wh/h", "60 Wh/h"]
    )
    assert _csv(page) == [header] + [
        ["energy", "Wh/h", f"2026-02-01T{minute}.000000Z", "", rate, rate, "1"]
        for minute, rate in (
            ("06:02:40", "120"),
            ("06:04:40", "90"),
            ("06:06:40", "60"),
            ("06:07:40", "0"),
            ("08:02:40", "240"),
            ("08:04:40", "60"),
        )
    ]
    _shot(page, viewer, "meter-history-rate")

    # The historical range, not today's clock, determines both freshness and newness.
    _open(page, viewer, "devices", tab="meters", device=devices.COUNTER,
          **{"from": "2026-02-01T08:02:00Z", "to": "2026-02-01T08:04:00Z"})  # fmt: skip
    expect(page.get_by_text("New in range", exact=True)).to_be_visible()
    expect(page.get_by_text("Stale heartbeat", exact=True)).to_have_count(0)
    expect(page.get_by_text("Low battery", exact=True)).to_have_count(0)
    _shot(page, viewer, "meter-history-new")

    _open(page, viewer, "devices", tab="sensors", device=devices.SPARSE)
    compare = page.get_by_label("Overlay series")
    compare.check()
    overlay = page.get_by_role("figure", name="Series overlay")
    expect(overlay.locator("path")).to_have_count(2)
    expect(overlay).to_contain_text("0 to 15 C")
    expect(overlay).to_contain_text("52 to 52 F")
    expect(overlay.locator("path").first).to_have_attribute("d", re.compile(r"^(M[^ML]+h0){4}$"))
    _shot(page, viewer, "sensor-history-overlay")
    compare.uncheck()
    expect(overlay).to_have_count(0)
    expect(_chart(page, "C")).to_be_visible()


def _telemetry(page: Page, viewer: Viewer) -> None:
    with TemporaryDirectory() as folder:
        devices.fill(viewer.pg, Path(folder), devices.telemetry())
    _open(page, viewer, "devices", tab="sensors")
    page.get_by_role("link", name=re.compile("EX-Test")).filter(has_text="RAMSES").click()
    measured = page.get_by_role("figure", name="level (dB)")
    measured.locator("summary").click()
    expect(measured.get_by_role("link", name="3 dB", exact=True)).to_be_visible()

    page.get_by_role("link", name="Telemetry", exact=True).click()
    page.get_by_label("Reading name", exact=True).fill("voltage")
    page.get_by_label("Unit", exact=True).fill("V")
    page.get_by_role("button", name="Filter readings").click()
    page.get_by_role("link", name=re.compile(r"432\.125 MHz")).filter(
        has_text=re.compile("si443x", re.IGNORECASE)
    ).click()
    chart = page.get_by_role("figure", name="voltage (V)", exact=True)
    chart.locator("summary").click()
    expect(chart.get_by_role("link")).to_have_text(["0 V", "12 V"])
    expect(_chart(page, "C")).to_have_count(0)


def _remove_channel_chips(page: Page, viewer: Viewer, *, keyboard: bool = False) -> None:
    filters = {"name": "voltage", "unit": "V", "from": "2026-03-05T00:00:00Z"}
    chips = page.get_by_role("group", name="Filters in use")
    actions = ("Protocol: si443x", "Channel: 432.125 MHz")
    for label in reversed(actions) if keyboard else actions:
        _open(page, viewer, "devices", tab="telemetry", protocol="si443x",
              freq_hz=str(devices.TELEMETRY_HZ), **filters)  # fmt: skip
        chart = page.get_by_role("figure", name="voltage (V)", exact=True)
        expect(chart).to_be_visible()
        button = chips.get_by_role("button", name=f"Remove the filter {label}", exact=True)
        with page.expect_response(lambda response: "/api/v1/devices?" in response.url) as changed:
            if keyboard:
                viewer.tab_to(page, button)
                page.keyboard.press("Enter")
            else:
                button.click()
        reply = changed.value
        assert reply.ok, f"Removing {label} left an invalid telemetry channel"
        assert parse_qs(urlsplit(reply.url).query) == {"tab": ["telemetry"], **{
            key: [value] for key, value in filters.items()
        }}  # fmt: skip
        expect(page.get_by_role("link", name=re.compile("Example telemetry"))).to_be_visible()
        expect(chart).to_have_count(0)


def check(page: Page, viewer: Viewer) -> None:
    _prepare(viewer)
    _tyres(page, viewer)
    _open(page, viewer, "devices", tab="sensors")
    sensor = page.get_by_role("link", name=SPARSE, exact=True)
    card = page.get_by_role("listitem").filter(has=sensor)
    expect(card.get_by_role("link")).to_have_count(2)  # device and one source for both times
    expect(card.get_by_role("list", name="Current readings")).to_contain_text("Temperature 15 C")
    expect(card).to_contain_text("433.000 MHz")
    recent = page.get_by_role("listitem").filter(has_text="EX-Reports")
    expect(recent.get_by_role("link")).to_have_count(3)
    expect(recent).to_contain_text("0 C")
    expect(recent).to_contain_text("Encrypted")
    dual = page.get_by_role("listitem").filter(has_text="Sensor (EX-Dual) · EX-Sparse")
    current = dual.get_by_role("list", name="Current readings")
    expect(current).to_contain_text("Temperature 0 C")
    expect(current).to_contain_text("Humidity 30 %")
    _open(page, viewer, "devices", tab="sensors", name="temperature")
    expect(dual.get_by_role("link")).to_have_count(2)
    expect(dual).to_contain_text("0 C")
    expect(dual).to_contain_text("30 %")
    expect(dual.get_by_text("Check passed", exact=True)).to_have_count(2)
    _open(page, viewer, "devices", tab="sensors")
    sensor.click()
    chart = _chart(page, "C")
    expect(chart).to_be_visible()
    expect(_chart(page, "F")).to_be_visible()
    path = chart.locator(".plot svg path")
    expect(path).to_have_attribute("d", re.compile(r"^(M[^ML]+h0){4}$"))
    chart.locator("summary").click()
    expect(chart.get_by_role("table").get_by_role("row")).to_have_count(5)
    zero = chart.get_by_role("link", name="0 C", exact=True)
    href = zero.get_attribute("href")
    assert href is not None
    _shot(page, viewer, "sensors")
    chart.locator(".plot").click(position={"x": 1, "y": 100})
    _opened(page, href, "EX-Sparse")
    page.keyboard.press("Escape")
    expect(page.locator("#panel")).not_to_be_visible()
    next_point = chart.get_by_role("link", name="5 C", exact=True)
    second = next_point.get_attribute("href")
    assert second is not None and second != href
    next_point.click()
    _opened(page, second, "EX-Sparse")
    page.keyboard.press("Escape")
    expect(page.locator("#panel")).not_to_be_visible()

    expect(next_point).to_be_focused()
    expect(chart.get_by_role("table")).to_be_visible()
    page.get_by_label("Reading name", exact=True).fill("temperature")
    page.get_by_label("Unit", exact=True).fill("F")
    page.get_by_role("button", name="Filter readings").click()
    expect(_chart(page, "F")).to_be_visible()
    expect(_chart(page, "C")).to_have_count(0)
    expect(page.get_by_text("5 receptions, 1 reading", exact=True)).to_be_visible()

    _open(page, viewer, "devices", tab="sensors", device=devices.BUSY, name="temperature", unit="C")
    chart = _chart(page, "C")
    chart.locator("summary").click()
    early = chart.get_by_role("link", name=re.compile("-48 C.*101 C.*150 readings"))
    early.click()
    chart.locator("summary").click()
    expect(chart.get_by_role("link")).to_have_count(150)
    expect(chart.get_by_role("link", name="-48 C", exact=True)).to_be_visible()
    identity = page.get_by_role("link", name="Open identity").get_attribute("href")
    assert identity and "routine=yes" in identity and "from=" in identity and "to=" in identity
    page.go_back()
    expect(early).to_be_visible()

    # A zoom can end a microsecond after the last reading. Changing just the unit
    # must not swap the final reading for the one before the start.
    limits = {"from": "2026-02-02T00:00:00.500000Z", "to": "2026-02-02T00:01:00.000001Z"}
    _open(page, viewer, "devices", tab="sensors", device=devices.BUSY, name="temperature", **limits)
    expect(chart).to_be_visible()
    page.get_by_label("Unit", exact=True).fill("C")
    page.get_by_role("button", name="Filter readings").click()
    chart.locator("summary").click()
    expect(chart.get_by_role("link", name="12 C", exact=True)).to_be_visible()
    expect(chart.get_by_role("link", name="-48 C", exact=True)).to_have_count(0)

    page.locator("input[name=from]").fill("2026-10-25T01:00:00")
    page.locator("input[name=to]").fill("2026-10-25T01:30:00")
    page.get_by_role("button", name="Filter readings").click()
    limits = parse_qs(urlsplit(page.url).fragment.partition("?")[2])
    assert limits["from"] == ["2026-10-25T00:00:00.000Z"]
    assert limits["to"] == ["2026-10-25T01:30:00.000Z"]

    _open(page, viewer, "devices", tab="sensors", device=devices.LONG)
    long_path = _chart(page, "C").locator(".plot svg path")
    expect(long_path).to_have_attribute("d", re.compile(r"^(M[^ML]+L[^ML]+){3}$"))
    _shot(page, viewer, "sensor-gaps")

    _open(page, viewer, "devices", tab="sensors", device=devices.REPORTS)
    expect(page.get_by_text("3 receptions, 1 reading", exact=True)).to_be_visible()
    reports = page.get_by_role("table", name="Recent receptions")
    expect(reports.get_by_role("row", name=re.compile("Encrypted.*Check passed"))).to_have_count(2)
    expect(reports.get_by_role("row", name=re.compile("0 C.*Check passed"))).to_have_count(1)

    _open(page, viewer, "devices", tab="meters")
    expect(page.get_by_text("12 receptions, 0 readings", exact=True)).to_be_visible()
    _shot(page, viewer, "meters")
    page.get_by_role("link", name="Wireless M-Bus meter · EX-States", exact=True).click()
    recent = page.get_by_role("table", name="Recent receptions")
    expect(recent.get_by_role("row", name=re.compile("Not decoded.*Check failed"))).to_have_count(1)
    expect(recent.get_by_role("row", name=re.compile("Not decoded.*No check"))).to_have_count(1)
    expect(
        recent.get_by_role("row", name=re.compile("Reading missing.*Check passed"))
    ).to_have_count(1)
    expect(recent.get_by_role("row", name=re.compile("Encrypted.*Check passed"))).to_have_count(1)
    expect(recent.get_by_role("row", name=re.compile("0 Wh.*Check passed"))).to_have_count(1)
    _shot(page, viewer, "meter-states")

    # Delay only the count request until the real list is visible. Hold the
    # database table long enough for that separate request to time out.
    page.evaluate("""() => {
        const real = window.fetch;
        window.fetch = async (url, options) => {
            if (url.includes('/packets/count')) {
                window.fetch = real;
                await new Promise(resolve => window.countNow = resolve);
            }
            return real(url, options);
        };
    }""")
    _open(page, viewer, "packets")
    rows = page.get_by_role("table", name="Packets")
    expect(rows).to_be_visible()
    viewer.expected.add("504 for /api/v1/packets/count")
    with viewer.pg.transaction():
        viewer.pg.execute("LOCK TABLE event IN ACCESS EXCLUSIVE MODE")
        page.evaluate("window.countNow()")
        retry = page.get_by_role("button", name="Retry count")
        expect(retry).to_be_visible()
    viewer.expected.clear()
    first = rows.get_by_role("row").nth(1).element_handle()
    retry.click()
    expect(page.get_by_text(re.compile(r"^\d+ packets$"))).to_be_visible()
    assert first.evaluate("row => row.isConnected")
    expect(rows.get_by_role("row", name=re.compile("EX A.*Check failed"))).to_have_count(1)
    expect(rows.get_by_role("row", name=re.compile("EX A.*No check"))).to_have_count(1)
    disclosed = rows.get_by_role("row", name=re.compile("EX Frame.*EX08"))
    expect(disclosed.get_by_text("Encrypted · headers only", exact=True)).to_be_visible()
    path_column = rows.get_by_role("columnheader", name="Path", exact=True).evaluate(
        "th => th.cellIndex"
    )
    path = disclosed.get_by_role("cell").nth(path_column)
    expect(path).to_be_visible()
    expect(path).to_have_text("Not shown")
    expect(disclosed.get_by_text("4800 Bd", exact=True)).to_be_visible()
    for words in (
        "No payload check",
        "Present · Passed",
        "Present · Not verified",
        "Presence not known",
    ):
        expect(rows.get_by_text(words, exact=True)).to_be_visible()
    _shot(page, viewer, "packets")
    hop = rows.get_by_role("link", name="EX03", exact=True)
    expect(hop, "Packet hop is not a filter link").to_be_visible()
    hop.click()
    expect(page.locator("input[name=path]")).to_have_value("EX03")
    expect(page.get_by_text("1 packet", exact=True)).to_be_visible()
    expect(rows.get_by_text("Check failed", exact=True)).to_be_visible()
    page.get_by_role("combobox", name="Type", exact=True).select_option("ax25")
    page.get_by_label("Symbol rate (Bd)", exact=True).fill("1200")
    page.get_by_label("Variant", exact=True).fill("EX A")
    page.get_by_label("Address", exact=True).fill("EX01")
    page.locator("input[name=path]").fill("EX02")
    page.get_by_role("combobox", name="Check", exact=True).select_option("none")
    page.get_by_role("button", name="Filter packets").click()
    expect(page.get_by_text("1 packet", exact=True)).to_be_visible()
    expect(rows.get_by_role("row")).to_have_count(2)
    expect(rows.get_by_role("row", name=re.compile("EX A.*No check"))).to_have_count(1)
    _history(page, viewer)
    _telemetry(page, viewer)
    _remove_channel_chips(page, viewer)


def keyboard(page: Page, viewer: Viewer) -> None:
    _prepare(viewer)
    with TemporaryDirectory() as folder:
        devices.fill(viewer.pg, Path(folder), devices.telemetry())
    _remove_channel_chips(page, viewer, keyboard=True)
    _open(page, viewer, "devices", tab="sensors")
    card = page.get_by_role("link", name=SPARSE, exact=True)
    expect(card).to_be_visible()
    viewer.tab_to(page, card)
    page.keyboard.press("Enter")
    chart = _chart(page, "C")
    slider = chart.get_by_role("slider")
    expect(slider).to_be_visible()
    viewer.tab_to(page, slider)
    expect(slider).to_have_attribute("aria-valuenow", "1")
    page.keyboard.press("ArrowRight")
    expect(slider).to_have_attribute("aria-valuenow", "2")
    page.keyboard.press("ArrowLeft")
    expect(slider).to_have_attribute("aria-valuenow", "1")
    page.keyboard.press("Enter")
    expect(
        page.locator("#panel").get_by_role("heading", name="EX-Sparse", exact=True)
    ).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.locator("#panel")).not_to_be_visible()
    expect(slider).to_be_focused()
    summary = chart.locator("summary")
    viewer.tab_to(page, summary)
    page.keyboard.press("Enter")
    link = chart.get_by_role("link", name="5 C", exact=True)
    href = link.get_attribute("href")
    assert href is not None
    viewer.tab_to(page, link)
    page.keyboard.press("Enter")
    _opened(page, href, "EX-Sparse")
    page.keyboard.press("Escape")

    expect(link).to_be_focused()
    expect(chart.get_by_role("table")).to_be_visible()
    tabs = page.get_by_role("navigation", name="Kind of data")
    viewer.tab_to(page, tabs.get_by_role("link", name="Packets"))
    page.keyboard.press("Enter")
    rows = page.get_by_role("table", name="Packets")
    expect(rows).to_be_visible()
    viewer.tab_to(page, page.get_by_role("combobox", name="Check", exact=True))
    page.keyboard.press("End")
    viewer.tab_to(page, page.get_by_role("button", name="Filter packets"))
    page.keyboard.press("Enter")
    expect(rows.get_by_text("No check", exact=True)).to_have_count(3)
    expect(rows.get_by_text("Check failed", exact=True)).to_have_count(0)
    address = rows.get_by_role("link", name="EX01", exact=True)
    expect(address, "Packet address is not a filter link").to_be_visible()
    viewer.tab_to(page, address)
    page.keyboard.press("Enter")
    expect(page.get_by_label("Address", exact=True)).to_have_value("EX01")
    expect(page.get_by_text("1 packet", exact=True)).to_be_visible()
    expect(rows.get_by_text("No check", exact=True)).to_have_count(1)
    expect(rows.get_by_text("Check failed", exact=True)).to_have_count(0)
