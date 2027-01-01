"""Snooze a rule briefly, find it by name and resume it after reloading."""

from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from playwright.sync_api import Page, expect

from tools.viewer.check_edits import activate
from tools.viewer.check_search import prepare, visit
from tools.viewer.run import Viewer

EDITS = True


def exercise(page: Page, viewer: Viewer, *, keys: bool) -> None:
    prepare(viewer)
    address = urlsplit(viewer.url)
    headers = {"Origin": f"{address.scheme}://{address.netloc}"}
    api = f"{viewer.url}api/v1/alerts"
    for name, word in (("Lantern", "bright"), ("Torch", "flash")):
        draft = {"name": name, "when": "word", "word": word}
        preview = page.request.post(f"{api}/preview", data=draft, headers=headers)
        saved = page.request.post(
            f"{api}/save", data=draft | {"token": preview.json()["token"]}, headers=headers
        )
        assert saved.ok, saved.text()
    visit(page, viewer, "#/alerts?tab=on")
    heading = page.get_by_role("heading", name="Lantern", exact=True)
    expect(heading).to_be_visible()
    search = page.get_by_role("searchbox", name="Find alerts")
    assert search.count() == 1, "Alerts has no rule search control"
    if keys:
        viewer.tab_to(page, search)
        page.keyboard.type("lantern")
    else:
        search.fill("lantern")
    expect(page.get_by_role("heading", name="Torch", exact=True)).to_have_count(0)
    press = activate(page, viewer, keys)
    press(page.get_by_text("Snooze", exact=True))
    before = datetime.now(UTC) + timedelta(minutes=15)
    press(page.get_by_role("button", name="Snooze for 15 minutes"))
    resume = page.get_by_role("button", name="Resume now")
    expect(resume).to_be_visible()
    [alert] = [one for one in page.request.get(api).json()["alerts"] if one["name"] == "Lantern"]
    assert abs(datetime.fromisoformat(alert["snoozed_until"]) - before) < timedelta(seconds=20)
    page.reload()
    expect(search).to_have_value("lantern")
    press(resume)
    expect(resume).to_have_count(0)


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=True)
