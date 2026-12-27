"""Invented device counts, reading links and packet filters through the real browser and API."""

from __future__ import annotations

import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import Locator, Page, expect

from tests.viewer.data import devices
from tools.viewer.check_search import prepare
from tools.viewer.run import Viewer

SPARSE = "rtl433/example · EX-Sparse"


def _open(page: Page, viewer: Viewer, screen: str, **filters: str) -> None:
    page.goto(f"{viewer.url}#/{screen}?{urlencode(filters)}")


def _prepare(viewer: Viewer) -> None:
    with TemporaryDirectory() as folder:
        devices.fill(viewer.pg, Path(folder))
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


def check(page: Page, viewer: Viewer) -> None:
    _prepare(viewer)
    _open(page, viewer, "devices", tab="sensors")
    sensor = page.get_by_role("link", name=SPARSE, exact=True)
    card = page.get_by_role("listitem").filter(has=sensor)
    expect(card.get_by_role("link")).to_have_count(2)  # device and one source for both times
    expect(card).to_contain_text("temperature")
    expect(card).to_contain_text("15 C")
    expect(card).to_contain_text("433.000 MHz")
    recent = page.get_by_role("listitem").filter(has_text="EX-Reports")
    expect(recent.get_by_role("link")).to_have_count(3)
    expect(recent).to_contain_text("0 C")
    expect(recent).to_contain_text("Encrypted")
    dual = page.get_by_role("listitem").filter(has_text="rtl433/EX-Dual · EX-Sparse")
    expect(dual).to_contain_text("temperature")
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
    page.go_back()
    next_point = chart.get_by_role("link", name="5 C", exact=True)
    second = next_point.get_attribute("href")
    assert second is not None and second != href
    next_point.click()
    _opened(page, second, "EX-Sparse")
    page.go_back()

    page.get_by_role("textbox", name="Reading name", exact=True).fill("temperature")
    page.get_by_role("textbox", name="Unit", exact=True).fill("F")
    page.get_by_role("button", name="Filter readings").click()
    expect(_chart(page, "F")).to_be_visible()
    expect(_chart(page, "C")).to_have_count(0)
    expect(page.get_by_text("5 receptions, 1 reading", exact=True)).to_be_visible()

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
    page.get_by_role("link", name="wmbus · EX-States", exact=True).click()
    recent = page.get_by_role("table", name="Recent receptions")
    expect(recent.get_by_role("row", name=re.compile("Not decoded.*Check failed"))).to_have_count(1)
    expect(recent.get_by_role("row", name=re.compile("Not decoded.*No check"))).to_have_count(1)
    expect(
        recent.get_by_role("row", name=re.compile("Reading missing.*Check passed"))
    ).to_have_count(1)
    expect(recent.get_by_role("row", name=re.compile("Encrypted.*Check passed"))).to_have_count(1)
    expect(recent.get_by_role("row", name=re.compile("0 Wh.*Check passed"))).to_have_count(1)
    _shot(page, viewer, "meter-states")

    _open(page, viewer, "packets")
    rows = page.get_by_role("table", name="Packets")
    expect(rows.get_by_role("row", name=re.compile("EX A.*Check failed"))).to_have_count(1)
    expect(rows.get_by_role("row", name=re.compile("EX A.*No check"))).to_have_count(1)
    disclosed = rows.get_by_role("row", name=re.compile("EX Frame.*EX08"))
    expect(disclosed.get_by_text("Encrypted", exact=True)).to_be_visible()
    expect(disclosed.get_by_text("Not shown", exact=True)).to_be_visible()
    expect(disclosed.get_by_text("4800 Bd", exact=True)).to_be_visible()
    for words in (
        "No payload check",
        "Present · Passed",
        "Present · Not verified",
        "Presence not known",
    ):
        expect(rows.get_by_text(words, exact=True)).to_be_visible()
    _shot(page, viewer, "packets")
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


def keyboard(page: Page, viewer: Viewer) -> None:
    _prepare(viewer)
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
    page.keyboard.press("Enter")
    expect(
        page.locator("#panel").get_by_role("heading", name="EX-Sparse", exact=True)
    ).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.locator("#panel")).not_to_be_visible()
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
