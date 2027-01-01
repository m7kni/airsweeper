"""Submit a packet range, inspect its grouped receptions and download the displayed page."""

import csv
import json
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Page, expect

from airsweeper import listen_search, listen_store
from tests.viewer import data
from tools.viewer.check_edits import activate
from tools.viewer.check_live_fields import empty_live
from tools.viewer.check_player import until
from tools.viewer.check_search import prepare
from tools.viewer.run import Viewer

FROM = "2026-02-02T03:00:00.000Z"
UNTIL = "2026-02-02T03:01:00.000Z"


def exercise(page: Page, viewer: Viewer, *, keys: bool) -> None:
    made = data.Recording(
        "packet-dates", "=EX-Receiver-2", datetime(2026, 2, 2, 2, 59, tzinfo=UTC), data.PAGER
    )
    for second, address in ((59, "EX01"), (60, "EX02"), (120, "EX03")):
        made.heard("ax25", second, snr_db=12.5, decoded={"type": "UI", "address": address})
    with TemporaryDirectory() as folder:
        path = Path(folder) / "packet-dates.db"
        with listen_store.run(path, {}) as (db, run):
            listen_store.insert(db, run, data.AUDIO, made.rows, made.source)
        listen_search.sync(viewer.pg, path)
    prepare(viewer)
    # Let the real packet list arrive after the operator has started filling the form.
    page.add_init_script("""const request = window.fetch;
    window.fetch = async (url, options) => {
      if (new URL(url, location.href).pathname === '/api/v1/packets' && !sessionStorage.packetChoices) {
        sessionStorage.packetChoices = 'held';
        await new Promise(resolve => { window.packetChoices = resolve; });
      }
      return request(url, options);
    };""")
    page.goto(f"{viewer.url}#/packets?type=ax25")
    until(page, "typeof window.packetChoices === 'function'")
    form = page.get_by_role("search", name="Filter packets")
    alert = form.get_by_role("alert", include_hidden=True)
    empty_live(alert, "Packet date alert")
    start = form.get_by_label("From (London)", exact=True)
    stop = form.get_by_label("Until (London)", exact=True)
    try:
        assert start.is_visible() and stop.is_visible(), "Packets did not offer date inputs"
        # Playwright sets the values of the Chromium date widget without a pointer.
        start.fill("2026-02-02T03:00")
        stop.fill("2026-02-02T02:59")
    finally:
        page.evaluate("window.packetChoices()")
    packets = page.get_by_role("table", name="Packets", exact=True)
    expect(packets.get_by_role("cell", name="EX03", exact=True)).to_be_visible()
    expect(start).to_have_value("2026-02-02T03:00")
    press = activate(page, viewer, keys)
    submit = form.get_by_role("button", name="Filter packets")
    press(submit)
    expect(alert).to_have_text("From must be before Until.")
    expect(alert).to_be_visible()
    expect(stop).to_be_focused()
    expect(stop).to_have_accessible_description("From must be before Until.")
    expect(stop).to_have_attribute("aria-invalid", "true")
    stop.fill("2026-02-02T03:01")
    empty_live(alert, "Cleared packet date alert")
    expect(stop).not_to_have_attribute("aria-invalid", "true")
    expect(stop).not_to_have_attribute("aria-describedby", "packet-date-error")
    press(submit)
    expect(packets.get_by_role("cell", name="EX02", exact=True)).to_be_visible()
    expect(page.get_by_text("1 packet", exact=True)).to_be_visible()
    expect(packets.locator("tbody tr")).to_have_count(1)
    params = parse_qs(urlsplit(page.url).fragment.split("?", 1)[1])
    assert params == {"type": ["ax25"], "from": [FROM], "to": [UNTIL]}
    endpoint = f"{viewer.url}api/v1/packets"
    check = page.request.get(endpoint, params={"type": "ax25", "from": FROM, "to": UNTIL})
    assert check.ok and [row["address"] for row in check.json()["items"]] == ["EX02"]
    page.reload()
    expect(start).to_have_value("2026-02-02T03:00")
    expect(stop).to_have_value("2026-02-02T03:01")
    expect(packets.get_by_role("cell", name="EX02", exact=True)).to_be_visible()

    # The grouping is a view of this page. The downloads contain the same table projection.
    grouping = form.get_by_role("combobox", name="Group this page", exact=True)
    if keys:
        grouping.press("End")
    else:
        grouping.select_option("frequency")
    press(submit)
    grouped = page.get_by_role("table", name="Packets: 150.000 MHz", exact=True)
    expect(grouped.get_by_role("cell", name="12.5 dB", exact=True)).to_be_visible()
    expect(grouped.get_by_role("cell", name="Frame: UI", exact=True)).to_be_visible()
    expect(grouped.get_by_role("columnheader", name="Payload check (LoRa)")).to_have_count(0)
    with page.expect_download() as waiting:
        press(page.get_by_role("button", name="Download page as CSV", exact=True))
    with waiting.value.path().open(newline="", encoding="utf-8") as saved:
        [row] = list(csv.DictReader(saved))
    assert (row["address"], row["freq_hz"], row["receiver"]) == (
        "EX02",
        "150000000",
        "'=EX-Receiver-2",
    )
    with page.expect_download() as waiting:
        press(page.get_by_role("button", name="Download page as JSON", exact=True))
    [row] = json.loads(waiting.value.path().read_text(encoding="utf-8"))
    assert (row["address"], row["snr_db"], row["receiver"]) == ("EX02", 12.5, "=EX-Receiver-2")

    press(page.get_by_role("button", name=f"Remove the filter From: {FROM}", exact=True))
    expect(grouping).to_have_value("frequency")
    expect(grouped.get_by_role("cell", name="EX01", exact=True)).to_be_visible()


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=True)
