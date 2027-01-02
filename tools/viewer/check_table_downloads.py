"""Read downloads from filtered viewer tables with a pointer and with the keyboard."""

import csv
import json
from collections.abc import Callable
from datetime import datetime
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import Locator, Page, expect

from tests.viewer.data import trunked
from tests.viewer.test_unknown import family
from tools.viewer.check_analysis import begin
from tools.viewer.check_calls import load
from tools.viewer.check_edits import activate
from tools.viewer.check_search import catch_up, visit
from tools.viewer.check_trunked import address
from tools.viewer.run import Viewer


def download(page: Page, press: Callable[[Locator], None], control: Locator, filename: str) -> str:
    with page.expect_download(timeout=15_000) as pending:
        press(control)
    saved = pending.value
    assert saved.suggested_filename == filename
    return saved.path().read_bytes().decode()


def analysis(page: Page, viewer: Viewer, press: Callable[[Locator], None]) -> None:
    begin(page, viewer, single=False)
    visit(page, viewer, "#/analysis?freq=149000000..151000000&receiver=EX-A&q=kind:call")
    table = page.get_by_role("table", name="Channel comparison")
    rate = table.get_by_role("button", name="Period 1 rate", exact=True)
    press(rate)
    press(rate)
    expect(table.get_by_role("rowheader").first).to_have_text("149.9875 MHz")
    section = page.locator("section").filter(has=table)
    json_button = section.get_by_role("button", name="Export JSON", exact=True)
    expect(json_button, "filtered Analysis comparison needs a JSON download").to_be_visible()
    exported = json.loads(download(page, press, json_button, "comparison.json"))
    assert [row["channel_hz"] for row in exported] == [None, 149987500, 150000000]
    assert exported[1]["change_percent"] == -100
    assert exported[2]["period_2_transmissions_per_hour"] == 16 / 1.5
    expect(section.get_by_role("button", name="Export CSV", exact=True)).to_have_count(0)
    legacy = download(
        page, press, section.get_by_role("button", name="Download comparison CSV"), "comparison.csv"
    )
    header = (
        "channel_hz,period_1_transmissions_per_hour,period_2_transmissions_per_hour,"
        "delta_per_hour,change_percent,period_1_start,period_1_end,period_2_start,period_2_end"
    )
    assert legacy.startswith(header + "\r\n,") and not legacy.endswith("\n")
    assert [row["channel_hz"] for row in csv.DictReader(StringIO(legacy))] == [
        "",
        "149987500",
        "150000000",
    ]
    hour = page.get_by_role("table", name="First: Hour", exact=True)
    section = page.locator("section").filter(has=hour)
    controls = section.get_by_role("group", name="Export First: Hour", exact=True)
    rows = json.loads(
        download(
            page,
            press,
            controls.get_by_role("button", name="Export JSON"),
            "analysis-first-hours.json",
        )
    )
    assert sum(row["receptions"] for row in rows) == 23
    assert sum(row["covered_seconds"] for row in rows) == 7200
    assert all("recording" not in row and "receiver" not in row for row in rows)


def unknown(page: Page, viewer: Viewer, press: Callable[[Locator], None]) -> None:
    invented = family(size=3)
    for _, item in invented.rows[1:]:
        item["width_hz"] = 9123
    invented.rows[-1][1]["modulation"] = '=EXAMPLE("x,y")'
    load(viewer, invented)
    catch_up(viewer)
    visit(page, viewer, "#/unknown?view=signals&bandwidth_hz=9123")
    expect(page.get_by_role("table").locator("tbody tr")).to_have_count(2)
    rows = json.loads(
        download(
            page,
            press,
            page.get_by_role("button", name="Export JSON"),
            "unknown-clear-signals.json",
        )
    )
    assert [datetime.fromisoformat(row["heard_at"]).second for row in rows] == [3, 2]
    assert [row["bandwidth_hz"] for row in rows] == [9123, 9123]
    assert rows[0]["modulation"] == '=EXAMPLE("x,y")'
    assert all(not {"recording", "key", "uid", "group"} & row.keys() for row in rows)
    cells = list(
        csv.DictReader(
            StringIO(
                download(
                    page,
                    press,
                    page.get_by_role("button", name="Export CSV"),
                    "unknown-clear-signals.csv",
                )
            )
        )
    )
    assert cells[0]["modulation"] == '\'=EXAMPLE("x,y")'
    visit(page, viewer, "#/unknown?view=signals&bandwidth_hz=9124")
    expect(page.get_by_text("No matches on this page")).to_be_visible()
    expect(page.get_by_role("button", name="Export CSV")).to_have_count(0)


def trunked_tables(page: Page, viewer: Viewer, press: Callable[[Locator], None]) -> None:
    with TemporaryDirectory() as folder:
        trunked.fill(viewer.pg, Path(folder))
    catch_up(viewer)
    visit(page, viewer, address(tab="channels", system="DMR", sort="-freq"))
    order = page.get_by_role("combobox", name="Sort by", exact=True)
    expect(order).to_have_value("-freq")
    table = page.get_by_role("table", name="Trunked channels")
    cells = table.get_by_role("row").locator("td:first-child")

    def channels():
        return json.loads(
            download(
                page, press, page.get_by_role("button", name="Export JSON"), "trunked-channels.json"
            )
        )

    expect(cells).to_have_count(40)
    expect(table.get_by_role("columnheader", name="Unencrypted calls")).to_be_visible()
    top = channels()
    assert all(row["system"] == "DMR" and isinstance(row["freq_hz"], int) for row in top)
    assert [float(text.split()[0]) for text in cells.all_text_contents()] == [
        row["freq_hz"] / 1e6 for row in top
    ]
    assert all(
        row["first_heard_at"] == row["last_heard_at"] and isinstance(row["clear_calls"], int)
        for row in top
    )
    press(page.get_by_role("link", name="Show all", exact=True))
    expect(cells).to_have_count(68)
    expect(order).to_have_value("-freq")
    exported = channels()
    frequencies = [row["freq_hz"] for row in exported]
    assert len(exported) == 68 and exported[:40] == top
    assert frequencies == sorted(set(frequencies), reverse=True)

    visit(page, viewer, address(tab="channels", system="DMR", sort="-clear_calls"))
    expect(table.get_by_role("columnheader", name="Unencrypted calls")).to_be_visible()
    first_channel = channels()[0]
    assert first_channel["freq_hz"] == 450_000_000 and first_channel["clear_calls"] == 1

    visit(page, viewer, address(tab="frames", group=trunked.GROUP))
    rows = page.get_by_role("table", name="Frames", exact=True).locator("tbody tr")
    expect(rows).to_have_count(40)
    button = page.get_by_role("button", name="Export CSV", exact=True)
    first = download(page, press, button, "trunked-frames.csv")
    assert len(list(csv.DictReader(StringIO(first)))) == 40
    press(page.get_by_role("button", name="Show more", exact=True))
    expect(rows).to_have_count(80)
    appended = download(page, press, button, "trunked-frames.csv")
    cells = list(csv.DictReader(StringIO(appended)))
    assert appended.startswith(first) and len(cells) == 80
    assert {row["frame_type"] for row in cells} == {"control", "channel grant", "registration"}
    assert "EX-Handset" not in appended and "EX-Group" not in appended
    assert not {"recording", "key", "from", "to", "snippet", "possible_call"} & cells[0].keys()

    visit(page, viewer, address(tab="timeline", group=trunked.GROUP))
    press(page.get_by_text("Timeline as a table", exact=True))
    controls = page.get_by_role("group", name="Export timeline events")
    plotted = json.loads(
        download(
            page,
            press,
            controls.get_by_role("button", name="Export JSON"),
            "trunked-timeline-events.json",
        )
    )
    assert [datetime.fromisoformat(row["start"]).minute for row in plotted] == [3, 4]
    assert [row["activity"] for row in plotted] == ["Call", "Call"]
    assert all(row["freq_hz"] == 450_000_000 and "label" not in row for row in plotted)

    for sort, title, metric, unit in (
        ("-events", "Busiest channels", "events", "items"),
        ("-calls", "Ranked channels", "calls", "calls"),
    ):
        visit(page, viewer, address(system="DMR", sort=sort))
        chart = page.get_by_role("figure", name=title)
        expect(chart.get_by_role("button", name="Export CSV")).to_have_count(0)
        press(chart.get_by_text("Show as a table", exact=True))
        table = chart.get_by_role("table")
        expect(table.get_by_role("columnheader", name=unit, exact=True)).to_be_visible()
        chart_rows = json.loads(
            download(
                page,
                press,
                chart.get_by_role("button", name="Export JSON"),
                "trunked-overview-channels.json",
            )
        )
        shown = table.locator("tbody tr")
        assert [int(text.replace(",", "")) for text in shown.locator("td").all_text_contents()] == [
            row[metric] for row in chart_rows
        ]
        assert chart_rows[0]["freq_hz"] == 450_000_000
        if metric == "calls":
            assert chart_rows[0] == {"freq_hz": 450_000_000, "system": "DMR", "calls": 2}


def exercise(page: Page, viewer: Viewer, *, keys: bool) -> None:
    press = activate(page, viewer, keys, most=350)
    analysis(page, viewer, press)
    unknown(page, viewer, press)
    trunked_tables(page, viewer, press)


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=True)
