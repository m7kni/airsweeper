"""Unread counts across follows agree with the corresponding activity reports."""

from urllib.parse import urlsplit

from playwright.sync_api import Page, expect

from tools.viewer.check_edits import activate
from tools.viewer.check_search import prepare, visit
from tools.viewer.run import Viewer

EDITS = True


def exercise(page: Page, viewer: Viewer, *, keys: bool) -> None:
    prepare(viewer)
    api = f"{viewer.url}api/v1/follows"
    address = urlsplit(viewer.url)
    headers = {"Origin": f"{address.scheme}://{address.netloc}"}
    follows = {}
    for name, kinds in (("Call activity", ["call"]), ("Message activity", ["message"])):
        response = page.request.post(
            api, data={"name": name, "filter": {"kinds": kinds}}, headers=headers
        )
        assert response.ok, response.text()
        key = response.json()["id"]
        detail = page.request.get(f"{api}/{key}").json()
        follows[name] = detail["new"] + detail["late"]
    visit(page, viewer, "#/following")
    expect(page.get_by_role("button", name="Mark all as seen")).to_be_visible()
    table = page.get_by_role("table", name="Follow overview")
    assert table.count() == 1, "Following has no unread overview table"
    for name, unread in follows.items():
        expect(table.get_by_role("row").filter(has_text=name)).to_contain_text(f"{unread} unread")
    press = activate(page, viewer, keys)
    press(table.get_by_role("link", name="Message activity"))
    press(page.get_by_role("button", name="Mark all as seen"))
    expect(table.get_by_role("row").filter(has_text="Message activity")).to_contain_text("0 unread")
    expect(table.get_by_role("row").filter(has_text="Call activity")).to_contain_text(
        f"{follows['Call activity']} unread"
    )


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=True)
