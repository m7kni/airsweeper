"""Read a day, follow its evidence and play invented sound in the real viewer."""

from urllib.parse import urlsplit

from playwright.sync_api import Page, expect

from airsweeper.harvest import leases
from tests.viewer.data import servers
from tests.viewer.data.unusual import weeks
from tools.viewer import check_calls
from tools.viewer.check_recordings import _job
from tools.viewer.check_search import prepare, settled, visit
from tools.viewer.run import Viewer

EDITS = True
SOUND = True


def check(page: Page, viewer: Viewer) -> None:
    key = check_calls.begin(page, viewer)
    visit(page, viewer, "#/day?date=2025-07-10")
    expect(page.get_by_role("heading", name="Daily summary")).to_be_visible()
    words = page.get_by_label("Words in calls")
    expect(words).to_be_visible(timeout=30000)
    words.fill("lantern")
    words.press("Enter")
    matches = page.get_by_role("region", name="Matching conversations")
    expect(matches.get_by_role("link")).to_have_attribute(
        "href",
        f"#/day?date=2025-07-10&item={key['ex-lamp-three.mp3']}&rec={check_calls.calls.recordings()[0].source['uid'][:32]}",
    )
    matches.get_by_role("button", name="Play conversation").click()
    expect(check_calls.status(page)).to_have_text("The end of the queue.", timeout=20000)
    page.keyboard.press("Escape")
    page.get_by_role("link", name="Next day", exact=True).click()
    expect(page.get_by_role("heading", name="Friday, 11 July 2025")).to_be_visible(timeout=15000)
    expect(page.get_by_role("main")).not_to_contain_text("false")
    page.get_by_role("link", name="12 July 2025", exact=False).click()
    expect(page.get_by_text("No recording for this day.", exact=True)).to_be_visible()
    page.go_back()
    expect(page.get_by_role("link", name="12 July 2025", exact=False)).to_be_focused()
    page.get_by_role("link", name="Previous day", exact=True).click()
    expect(page.get_by_label("Words in calls")).to_be_visible(timeout=15000)
    page.emulate_media(media="print")
    expect(page.get_by_role("heading", name="Thursday, 10 July 2025")).to_be_visible()
    expect(page.get_by_role("navigation", name="Main")).to_be_hidden()
    expect(page.get_by_role("button", name="Print")).to_be_hidden()
    page.emulate_media(media="screen")


def keyboard(page: Page, viewer: Viewer) -> None:
    check_calls.load(viewer, *weeks())
    prepare(viewer)
    visit(page, viewer, "#/home")
    daily = page.get_by_role("link", name="Daily summary", exact=True)
    viewer.tab_to(page, daily)
    page.keyboard.press("Enter")
    table = page.get_by_role("table", name="Busiest channels")
    expect(table).to_be_visible(timeout=35000)
    assert page.url.endswith("#/day?date=2026-04-11")
    first = table.get_by_role("link", name="150.000 MHz")
    viewer.tab_to(page, first)
    with page.expect_response(lambda r: urlsplit(r.url).path == "/api/v1/search") as response:
        page.keyboard.press("Enter")
    settled(page)
    result = response.value.json()
    assert len(result["items"]) == 8
    assert result["filter"]["from"].startswith("2026-04-10T23:")
    assert result["filter"]["to"].startswith("2026-04-11T23:")
    expect(page.get_by_label("From, in MHz")).to_have_value("150")
    expect(page.get_by_label("Below, in MHz")).to_have_value("150")
    page.go_back()
    expect(first).to_be_focused()
    expect(page.get_by_text("Search groups matching tunings", exact=False)).to_be_visible()
    previous = page.get_by_role("link", name="Previous day", exact=True)
    viewer.tab_to(page, previous)
    page.keyboard.press("Enter")
    expect(page.get_by_text("No recording for this day.", exact=True)).to_be_visible()
    page.go_back()
    expect(previous).to_be_focused()
    viewer.pg.execute(leases.SCHEMA, prepare=False)
    _job(viewer, 1, "ready")
    viewer.pg.execute(f"GRANT SELECT ON harvest_job TO {servers.READER}")
    page.keyboard.press("Enter")
    expect(page.get_by_text("No recording for this day has been loaded yet.")).to_be_visible()
    refresh = page.get_by_role("button", name="Refresh", exact=True)
    viewer.tab_to(page, refresh)
    with page.expect_response(lambda r: urlsplit(r.url).path == "/api/v1/day"):
        page.keyboard.press("Enter")
    expect(refresh).to_be_focused()
    assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
