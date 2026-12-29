"""Open the scope of an alert and mark the displayed unread summaries as seen."""

from urllib.parse import urlsplit

from playwright.sync_api import Page, expect

from tools.viewer.check_edits import activate
from tools.viewer.check_search import arrive, catch_up, count, prepare, settled
from tools.viewer.run import Viewer

EDITS = True


def exercise(page: Page, viewer: Viewer, *, keys: bool) -> None:
    prepare(viewer)
    press = activate(page, viewer, keys)
    api = f"{viewer.url}api/v1/alerts"
    address = urlsplit(viewer.url)
    headers = {"Origin": f"{address.scheme}://{address.netloc}"}
    for name, word in (("Blue items", "thimble"), ("Green items", "spindle")):
        draft = {"name": name, "when": "match", "search": {"q": f'text:"blue {word}" kind:message'}}
        preview = page.request.post(f"{api}/preview", data=draft, headers=headers)
        assert preview.ok, preview.text()
        saved = page.request.post(
            f"{api}/save", data={**draft, "token": preview.json()["token"]}, headers=headers
        )
        assert saved.ok, saved.text()
    arrive(viewer, "alert-examples", "blue thimble", "blue spindle", "green thimble")
    catch_up(viewer)

    page.goto(f"{viewer.url}#/alerts")
    expect(page.get_by_role("link", name="Unread (2)")).to_be_visible()
    alert = page.get_by_role("heading", name="Blue items").locator("xpath=ancestor::section")
    press(alert.get_by_text("Rule details", exact=True))
    search = alert.get_by_role("link", name="Open in Search")
    assert search.is_visible(), "Alert did not offer Open in Search"
    press(search)
    settled(page)
    expect(count(page)).to_have_text("1 item")
    expect(page.get_by_role("listitem").filter(has_text="blue thimble")).to_be_visible()
    page.go_back()
    press(page.get_by_role("button", name="Mark all seen", exact=True))
    expect(page.get_by_role("heading", name="No unread alerts")).to_be_visible()
    seen = page.request.get(api).json()["alerts"]
    assert {one["name"]: one["seen"]["count"] for one in seen if one["unread"] is None} == {
        "Blue items": 1,
        "Green items": 1,
    }
    press(page.get_by_role("link", name="Seen (2)"))
    expect(page.get_by_role("heading", name="Blue items")).to_be_visible()
    expect(page.get_by_role("heading", name="Green items")).to_be_visible()


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=True)
