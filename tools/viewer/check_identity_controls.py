"""The identity's dated activity plot, its name edit and its link to checked positions."""

from collections import Counter
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo

from playwright.sync_api import Locator, Page, expect

from tools.viewer.check_identity import RADIO, arrive_radio, of, prepare
from tools.viewer.run import Viewer

EDITS = True
START = "2025-10-25T23:33:00Z"
END = "2025-10-26T06:08:00Z"
FILTERS = {"id": RADIO, "from": START, "to": END}


def activity_controls(page: Page, viewer: Viewer, *, keys: bool) -> None:
    prepare(viewer)
    arrive_radio(viewer, "hourly-example")
    times = viewer.pg.execute(
        f"SELECT e.t FROM event e WHERE {of('EX-101', 'dmr-radio')} AND e.t >= %s AND e.t < %s",
        (START, END),
    ).fetchall()
    utc = [t.astimezone(ZoneInfo("UTC")) for (t,) in times]
    wanted = Counter((t.weekday(), t.hour) for t in utc)
    assert len(wanted) > 1, "the invented range must cross several occupied hours"

    def press(target: Locator) -> None:
        if keys:
            viewer.tab_to(page, target)
            page.keyboard.press("Enter")
        else:
            target.click()

    query = urlencode(FILTERS)
    result = page.request.get(f"{viewer.url}api/v1/identities/one?{query}")
    assert result.ok
    summary = result.json()
    assert "hourly" in summary, "Identity summary did not include hourly activity"
    assert len(summary["hourly"]) == 7 and all(len(day) == 24 for day in summary["hourly"])
    expected = [[wanted[day, hour] for hour in range(24)] for day in range(7)]
    assert summary["hourly"] == expected
    assert sum(wanted.values()) == summary["events"]

    page.goto(f"{viewer.url}#/identity?{query}")
    local = [t.astimezone(ZoneInfo("Europe/London")) for (t,) in times]
    wanted = Counter((t.weekday(), t.hour) for t in local)
    expected = [[wanted[day, hour] for hour in range(24)] for day in range(7)]
    chart = page.get_by_role("figure", name="Items by weekday and hour (London)")
    expect(chart).to_be_visible()
    press(chart.get_by_text("Show as a table", exact=True))
    assert (
        chart.locator("tbody tr").evaluate_all(
            "rows => rows.map(row => [...row.querySelectorAll('td')].map(cell => Number(cell.textContent)))"
        )
        == expected
    )
    press(page.get_by_role("button", name="Name this identity"))
    dialog = page.get_by_role("dialog")
    if keys:
        page.keyboard.type("Example receiver label")
    else:
        dialog.get_by_role("textbox", name="Name").fill("Example receiver label")
    press(dialog.get_by_role("button", name="Save"))
    expect(page.get_by_text("Example receiver label", exact=True)).to_be_visible()
    press(page.get_by_role("button", name="Rename", exact=True))
    expect(dialog.get_by_role("textbox", name="Name")).to_have_value("Example receiver label")
    page.keyboard.press("Escape")

    press(page.get_by_role("link", name="View on Map"))
    expect(page.get_by_text("No positions on this page", exact=True)).to_be_visible()
    params = parse_qs(urlsplit(page.url).fragment.split("?", 1)[1])
    assert all(params[key] == [value] for key, value in FILTERS.items()), params
    page.go_back()
    expect(chart).to_be_visible()
    expect(page.get_by_text("Example receiver label", exact=True)).to_be_visible()


def check(page: Page, viewer: Viewer) -> None:
    activity_controls(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    activity_controls(page, viewer, keys=True)
