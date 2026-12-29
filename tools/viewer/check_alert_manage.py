"""Edit a running alert and snooze it across a page reload."""

from urllib.parse import urlsplit

from playwright.sync_api import Page, expect

from tools.viewer.check_edits import activate
from tools.viewer.check_search import prepare
from tools.viewer.run import Viewer

EDITS = True


def exercise(page: Page, viewer: Viewer, *, keys: bool) -> None:
    prepare(viewer)
    press = activate(page, viewer, keys)
    api = f"{viewer.url}api/v1/alerts"
    address = urlsplit(viewer.url)
    headers = {"Origin": f"{address.scheme}://{address.netloc}"}
    draft = {"name": "Light", "when": "word", "word": "lantern"}
    preview = page.request.post(f"{api}/preview", data=draft, headers=headers)
    saved = page.request.post(
        f"{api}/save", data=draft | {"token": preview.json()["token"]}, headers=headers
    )
    assert saved.ok, saved.text()
    page.goto(f"{viewer.url}#/alerts?tab=on")
    expect(page.get_by_role("heading", name="Light", exact=True)).to_be_visible()
    edit = page.get_by_role("link", name="Edit alert")
    assert edit.is_visible(), "No edit action on a running alert"
    press(edit)
    expect(page.get_by_label("Word or phrase")).to_have_value("lantern")
    page.get_by_label("Word or phrase").fill("moon")
    page.get_by_label("Alert name").fill("Night")
    press(page.get_by_role("button", name="Preview"))
    save = page.get_by_role("button", name="Save alert")
    expect(save).to_be_enabled()
    press(save)
    expect(page.get_by_role("heading", name="Night", exact=True)).to_be_visible()
    press(page.get_by_role("button", name="Snooze for 1 hour"))
    resume = page.get_by_role("button", name="Resume now")
    expect(resume).to_be_visible()
    page.reload()
    expect(resume).to_be_visible()
    [alert] = page.request.get(api).json()["alerts"]
    assert alert["id"] == saved.json()["id"] and alert["word"] == "moon" and alert["snoozed_until"]


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=True)
