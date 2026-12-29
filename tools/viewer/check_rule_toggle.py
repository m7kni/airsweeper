"""Toggle a rule from its list without losing the preview or changing its search."""

from urllib.parse import urlsplit

from playwright.sync_api import Page, expect

from tools.viewer.check_edits import activate
from tools.viewer.check_search import arrive, catch_up, prepare
from tools.viewer.run import Viewer

EDITS = True


def exercise(page: Page, viewer: Viewer, *, keys: bool) -> None:
    prepare(viewer)
    arrive(viewer, "example-rule-toggle", "ceramic saucer", "striped saucer", "blue kettle")
    catch_up(viewer)
    api = f"{viewer.url}api/v1/rules"
    address = urlsplit(viewer.url)
    headers = {"Origin": f"{address.scheme}://{address.netloc}"}
    draft = {
        "name": "Example saucers",
        "tag": "Example tag",
        "enabled": False,
        "filters": {"q": ["text:saucer"]},
        "search": {"q": "text:saucer"},
    }
    preview = page.request.post(f"{api}/preview", data=draft, headers=headers)
    assert preview.ok, preview.text()
    result = preview.json()
    saved = page.request.post(
        f"{api}/save",
        data={**draft, "id": result["rule"]["id"], "token": result["token"]},
        headers=headers,
    )
    assert saved.ok, saved.text()
    [before] = page.request.get(api).json()["rules"]
    page.goto(f"{viewer.url}#/rules")
    row = page.get_by_role("listitem").filter(has_text="Example saucers")
    expect(row).to_be_visible()
    turn_on = row.get_by_role("button", name="Turn on", exact=True)
    assert turn_on.is_visible(), "Rules list did not offer a quick toggle"
    press = activate(page, viewer, keys)
    press(turn_on)
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text("2 matching items")
    press(dialog.get_by_role("button", name="Cancel"))
    assert page.request.get(api).json()["rules"] == [before]
    press(turn_on)
    press(dialog.get_by_role("button", name="Turn on", exact=True))
    turn_off = row.get_by_role("button", name="Turn off", exact=True)
    expect(turn_off).to_be_visible()
    [enabled] = page.request.get(api).json()["rules"]
    assert enabled == {**before, "enabled": True, "version": before["version"] + 1}
    press(turn_off)
    expect(dialog).to_contain_text("2 tags to remove")
    press(dialog.get_by_role("button", name="Turn off", exact=True))
    expect(turn_on).to_be_visible()
    assert page.request.get(api).json()["rules"] == [{**before, "version": before["version"] + 2}]
    remove = row.get_by_role("button", name="Remove rule")
    assert remove.is_visible(), "No removal action for a disabled rule"
    press(remove)
    press(dialog.get_by_role("button", name="Cancel"))
    expect(row).to_be_visible()
    press(remove)
    press(dialog.get_by_role("button", name="Remove rule"))
    expect(page.get_by_role("heading", name="No automatic rules yet")).to_be_visible()
    assert page.request.get(api).json()["rules"] == []


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=True)
