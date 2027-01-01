"""Open the scope of an alert and mark the displayed unread summaries as seen."""

import json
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

    def save(name, search):
        draft = {"name": name, "when": "match", "search": search}
        preview = page.request.post(f"{api}/preview", data=draft, headers=headers)
        assert preview.ok, preview.text()
        saved = page.request.post(
            f"{api}/save", data={**draft, "token": preview.json()["token"]}, headers=headers
        )
        assert saved.ok, saved.text()

    for name, word in (("Blue items", "thimble"), ("Green items", "spindle")):
        save(name, {"q": f'text:"blue {word}" kind:message'})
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

    def search_reply(filter_):
        reply = page.request.get(
            f"{viewer.url}api/v1/search", params={"filter": json.dumps(filter_)}
        )
        assert reply.ok, reply.text()
        return reply.json()

    [item] = search_reply({"words": [{"place": "text", "text": "blue thimble"}]})["items"]
    change = page.request.post(
        f"{viewer.url}api/v1/changes",
        data={
            "kind": "tag",
            "tag": "woven marker",
            "value": True,
            "items": [{"key": item["key"], "recording": item["recording"]}],
        },
        headers=headers,
    )
    assert change.ok, change.text()
    catch_up(viewer)
    tag_word = {"words": [{"place": "tag", "text": "woven"}]}
    assert [row["key"] for row in search_reply(tag_word)["items"]] == [item["key"]]
    assert search_reply({"tags": ["woven"]})["items"] == []
    save("Tag word", {"filter": tag_word})
    save("Type word", {"filter": {"words": [{"place": "type", "text": "example"}]}})
    supported = {
        "words": [{"text": "woven marker"}]
        + [
            {"place": place, "text": f"example {place}"}
            for place in ("text", "said", "note", "name", "place", "correction")
        ],
        "tags": ["woven marker"],
        "types": ["example"],
    }
    save("Supported words and exact filters", {"filter": supported})
    page.goto(f"{viewer.url}#/alerts?tab=on")

    def search_link(name):
        card = page.get_by_role("heading", name=name, exact=True).locator("xpath=ancestor::section")
        press(card.get_by_text("Rule details", exact=True))
        return card.get_by_role("link", name="Open in Search")

    # Structured links can carry scopes that this alert previously could not express as text.
    for name, wanted in (
        ("Tag word", tag_word),
        ("Type word", {"words": [{"place": "type", "text": "example"}]}),
        ("Supported words and exact filters", supported),
    ):
        with page.expect_response(lambda r: urlsplit(r.url).path == "/api/v1/search") as result:
            press(search_link(name))
        assert result.value.ok, result.value.text()
        assert result.value.json()["filter"] == wanted
        page.go_back()
        expect(page.get_by_role("heading", name="Tag word", exact=True)).to_be_visible()


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=True)
