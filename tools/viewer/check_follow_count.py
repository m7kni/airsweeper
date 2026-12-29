"""Show the selected follow's unread items, including imports after the shared mark."""

from urllib.parse import urlsplit

from playwright.sync_api import Page, expect

from tools.viewer.check_edits import activate
from tools.viewer.check_search import arrive, catch_up, prepare
from tools.viewer.run import Viewer

EDITS = True


def exercise(page: Page, viewer: Viewer, *, keys: bool) -> None:
    prepare(viewer)
    arrive(viewer, "first-follow-count", "white pebble", "black pebble")
    catch_up(viewer)
    api = f"{viewer.url}api/v1/follows"
    address = urlsplit(viewer.url)
    headers = {"Origin": f"{address.scheme}://{address.netloc}"}
    added = page.request.post(
        api, data={"name": "Example pebbles", "q": "text:pebble"}, headers=headers
    )
    assert added.ok, added.text()
    follow = f"{api}/{added.json()['id']}"
    initial = page.request.get(follow).json()
    assert (initial["new"], initial["late"]) == (2, 0)

    page.goto(f"{viewer.url}#/following")
    mark = page.get_by_role("button", name="Mark all as seen", exact=True)
    expect(mark).to_be_visible()
    unread = page.locator(".tile").filter(has_text="Unread items")
    assert unread.is_visible(), "Following did not show the unread total"
    expect(unread.locator("b")).to_have_text("2")
    press = activate(page, viewer, keys)
    press(mark)
    expect(unread.locator("b")).to_have_text("0")
    arrive(viewer, "late-follow-count", "grey pebble", "plain stone")
    catch_up(viewer)
    press(page.get_by_role("button", name="Refresh", exact=True))
    expect(unread.locator("b")).to_have_text("1")
    report = page.request.get(follow).json()
    assert (report["new"], report["late"]) == (0, 1)


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=True)
