"""Page, filter, compare and download invented sensor cards in the browser."""

import csv
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Page, expect

from airsweeper import listen_search, listen_store
from tests.viewer import data
from tools.viewer.check_edits import activate
from tools.viewer.check_player import until
from tools.viewer.check_search import prepare
from tools.viewer.run import Viewer


def exercise(page: Page, viewer: Viewer, *, keys: bool) -> None:
    r = data.Recording(
        "device-directory", "EX-Viewer", datetime(2026, 3, 9, tzinfo=UTC), data.SENSOR
    )

    def heard(name: str, t: int, *readings: tuple[str, str, int]) -> None:
        r.heard("sensor-rtl433", t, parties=[
            {"scheme": "rtl433/example", "value": f"EX-Directory-{name}", "role": "device"},
        ], measurements=[{"name": n, "unit": u, "value": v} for n, u, v in readings])  # fmt: skip

    for number in range(61):
        heard(f"Card-{number:02d}", 120 + number, ("temperature_C", "C", 9))
    heard("Compare-A", 10, ("temperature_C", "C", 13))
    heard("Compare-A", 15, ("temperature_C", "C", 17), ("example_scale", "=EX-unit", 4))
    heard("Compare-B", 20, ("temperature_C", "C", 10))
    heard("Compare-B", 30, ("temperature_C", "C", 11))
    heard("Archive", 2, ("example_archive_metric", "EX-archive-unit", 3))
    with TemporaryDirectory() as scratch:
        path = Path(scratch) / "device-directory.db"
        with listen_store.run(path, {}) as (db, run):
            listen_store.insert(db, run, data.AUDIO, r.rows, r.source)
        listen_search.sync(viewer.pg, path)
    prepare(viewer)

    page.goto(f"{viewer.url}#/devices?q=EX-Directory")
    more = page.get_by_role("link", name="More sensors", exact=True)
    expect(more).to_be_visible()
    expect(page.locator('#device-names option[value="example_archive_metric"]')).to_have_count(1)
    expect(page.locator('#device-units option[value="EX-archive-unit"]')).to_have_count(1)
    press = activate(page, viewer, keys)
    press(more)
    expect(
        page.get_by_role("heading", name="Sensor (example) · EX-Directory-Archive")
    ).to_be_visible()
    expect(page.get_by_role("link", name="Sensor (example) · EX-Directory-Card-60")).to_have_count(
        0
    )
    until(page, "scrollY === 0")

    form = page.get_by_role("search", name="Filter sensors")
    form.get_by_label("Device ID or name", exact=True).fill("EX-Directory-Compare")
    sort = form.get_by_role("combobox", name="Sort", exact=True)
    if keys:
        viewer.tab_to(page, sort)
        page.keyboard.press("Home")
        page.keyboard.press("ArrowDown")
        page.keyboard.press("ArrowDown")
    else:
        sort.select_option("readings")
    press(form.get_by_role("button", name="Filter readings"))
    card = page.get_by_role("listitem").filter(
        has=page.get_by_role("heading", name="Sensor (example) · EX-Directory-Compare-A")
    )
    current = card.get_by_role("list", name="Current readings")
    expect(current).to_contain_text("Temperature 17 C")
    expect(
        current.get_by_role("img", name="Temperature trend from 2 recent readings")
    ).to_be_visible()
    options = parse_qs(urlsplit(page.url).fragment.partition("?")[2])
    assert options["sort"] == ["readings"] and "after" not in options

    press(page.get_by_text("Compare device trends", exact=True))
    expect(page.get_by_role("figure", name="Device overlay").locator("path")).to_have_count(2)
    with page.expect_download() as captured:
        press(page.get_by_role("button", name="Download this page as CSV"))
    with captured.value.path().open(encoding="utf-8", newline="") as saved:
        rows = list(csv.DictReader(saved))
    assert {row["device_id"] for row in rows} == {
        "rtl433%2Fexample::EX-Directory-Compare-A",
        "rtl433%2Fexample::EX-Directory-Compare-B",
    }
    assert {row["value"] for row in rows if row["name"] == "temperature_C"} == {
        "10",
        "11",
        "13",
        "17",
    }
    assert {row["unit"] for row in rows if row["name"] == "example_scale"} == {"'=EX-unit"}


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=True)
