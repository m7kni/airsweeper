"""Rename, merge and delete shared tags after checking the affected count."""

from urllib.parse import urlsplit

from playwright.sync_api import Page, expect

from tools.viewer.check_edits import activate
from tools.viewer.check_search import arrive, catch_up, prepare
from tools.viewer.run import Viewer

EDITS = True


def exercise(page: Page, viewer: Viewer, *, keys: bool) -> None:
    prepare(viewer)
    arrive(viewer, "tag-management", "yellow thimble", "yellow spindle")
    catch_up(viewer)
    press = activate(page, viewer, keys)
    api = f"{viewer.url}api/v1"
    address = urlsplit(viewer.url)
    headers = {"Origin": f"{address.scheme}://{address.netloc}"}
    items = page.request.get(f"{api}/search", params={"q": "text:yellow"}).json()["items"]
    pairs = [{"key": item["key"], "recording": item["recording"]} for item in items[:2]]
    assert len(pairs) == 2
    for tag, targets in (("Cotton", pairs), ("Linen", pairs[:1])):
        reply = page.request.post(
            f"{api}/changes",
            headers=headers,
            data={"kind": "tag", "tag": tag, "value": True, "items": targets},
        )
        assert reply.ok, reply.text()
    page.goto(f"{viewer.url}#/tags")
    dialog = page.get_by_role("dialog")
    row = page.get_by_role("listitem").filter(has_text="Cotton")
    expect(row).to_be_visible()
    rename = row.get_by_role("button", name="Rename")
    assert rename.is_visible(), "No shared tag rename action"
    press(rename)
    dialog.get_by_label("New name").fill("Thread")
    press(dialog.get_by_role("button", name="Preview"))
    expect(dialog).to_contain_text("2 items")
    press(dialog.get_by_role("button", name="Rename tag"))
    thread = page.get_by_role("listitem").filter(has_text="Thread")
    expect(thread).to_be_visible()
    press(thread.get_by_role("button", name="Merge"))
    dialog.get_by_label("Merge into").select_option(label="Linen")
    press(dialog.get_by_role("button", name="Preview"))
    expect(dialog).to_contain_text("2 items")
    press(dialog.get_by_role("button", name="Merge tags"))
    expect(thread).to_have_count(0)
    linen = page.get_by_role("listitem").filter(has_text="Linen")
    expect(linen).to_contain_text("2 items")
    remove = linen.get_by_role("button", name="Delete")
    press(remove)
    expect(dialog).to_contain_text("2 items")
    press(dialog.get_by_role("button", name="Cancel"))
    expect(linen).to_be_visible()
    press(remove)
    press(dialog.get_by_role("button", name="Delete tag"))
    expect(linen).to_have_count(0)
    assert not {"Cotton", "Thread", "Linen"}.intersection(
        t["name"] for t in page.request.get(f"{api}/edits/tags").json()["tags"]
    )


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=True)
