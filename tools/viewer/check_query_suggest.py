"""Complete a search condition at the caret through the real viewer and its API."""

from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import Locator, Page, Request, expect

from tools.viewer.check_search import prepare, visit
from tools.viewer.run import Viewer

EDITS = True


def exercise(page: Page, viewer: Viewer, *, keys: bool) -> None:
    prepare(viewer)
    viewer.pg.execute(
        "INSERT INTO viewer.tag(name) VALUES (%s), (%s)",
        (r"Sample \ marker (test)", 'Sample "unrepresentable" marker'),
    )
    page.clock.set_fixed_time(datetime(2025, 10, 29, 10, tzinfo=UTC))
    visit(page, viewer)
    box = page.get_by_role("combobox", name="Search", exact=True)

    def edit(box: Locator, left: str, right: str = "") -> None:
        if keys:
            if not box.evaluate("node => node === document.activeElement"):
                viewer.tab_to(page, box)
            page.keyboard.press("ControlOrMeta+a")
            page.keyboard.insert_text(left + right)
        else:
            box.fill(left + right)
        for _ in right:
            page.keyboard.press("ArrowLeft")

    def option(name: str) -> Locator:
        return page.get_by_role("option", name=name, exact=True)

    def choose(name: str) -> None:
        item = option(name)
        expect(item).to_be_visible()
        if keys:
            # Each of these prefixes narrows the list to one option.
            page.keyboard.press("ArrowDown")
            expect(item).to_have_attribute("aria-selected", "true")
            page.keyboard.press("Enter")
        else:
            item.click()

    def submit(path: str, query: str) -> dict[str, Any]:
        with page.expect_response(
            lambda reply: (
                urlsplit(reply.url).path == path
                and parse_qs(urlsplit(reply.url).query).get("q") == [query]
            )
        ) as reply:
            page.keyboard.press("Enter")
        assert reply.value.ok, reply.value.text()
        return reply.value.json()

    edit(box, 'text:"blue kettle" kin', "junk check:passed")
    expect(option("kind:"), "a filter key can be completed at the caret").to_be_visible()
    choose("kind:")
    expect(box).to_have_value('text:"blue kettle" kind: check:passed')
    expect(box).to_be_focused()
    page.keyboard.insert_text("mes")
    choose("kind:message")
    expect(box).to_have_value('text:"blue kettle" kind:message check:passed')
    expect(box).to_be_focused()

    edit(box, "type:dmr check:passed field.opc")
    expect(page.get_by_role("option", name="field.opcode= · dmr", exact=True)).to_be_visible()
    page.keyboard.press("Escape")
    expect(box).to_have_attribute("aria-expanded", "false")

    edit(box, 'tag:"Sample ', 'junk" check:passed')
    tag = r'tag:"Sample \ marker (test)"'
    choose(tag)
    expect(box).to_have_value(tag + " check:passed")
    found = submit("/api/v1/search", tag + " check:passed")
    assert found["filter"]["tags"] == [r"Sample \ marker (test)"]

    # The header stays attached on navigation; its choices use actual recent activity.
    top = page.get_by_role("combobox", name="Search everything")
    edit(top, "id:EX-TG7")
    expect(
        page.get_by_role("option", name="id:dmr-group::EX-TG7 · EX-TG7", exact=True)
    ).to_be_visible()
    page.keyboard.press("Tab")
    expect(top).to_have_attribute("aria-expanded", "false")

    for address, label in (
        ("#/analysis", "Search both periods"),
        ("#/alerts?tab=new", "Search conditions"),
        ("#/rules?tab=new", "Search conditions"),
    ):
        visit(page, viewer, address)
        box = page.get_by_role("combobox", name=label, exact=True)
        box.wait_for()
        edit(box, "kind:cal")
        choose("kind:call")
        expect(box).to_have_value("kind:call")

    visit(page, viewer, "#/calls")
    fields: list[str] = []

    def fields_request(request: Request) -> None:
        if urlsplit(request.url).path == "/api/v1/search/fields":
            fields.append(request.url)

    page.on("request", fields_request)
    box = page.get_by_role("combobox", name="Search the calls", exact=True)
    expect(box, "Calls search has no query combobox").to_be_visible()
    identity = "dmr-group::EX-TG7"
    edit(box, f"id:{identity}", "junk type:dmr")
    choose(f"id:{identity} · EX-TG7")
    query = f"id:{identity} type:dmr"
    expect(box).to_have_value(query)
    expect(box).to_have_attribute("data-replay-exclude", "")
    found = submit("/api/v1/calls/conversations", query)
    assert found["filter"]["identities"] == [{"id": identity}]
    assert found["filter"]["types"] == ["dmr"]
    assert found["items"]
    expect(page).to_have_url(viewer.url + "#/calls?" + urlencode({"q": query}))

    page.go_back()
    expect(box).to_have_value("")
    expect(box).to_have_attribute("aria-expanded", "false")
    edit(box, "type:dmr field.opc")
    expect(option("field.opcode= · dmr")).to_be_visible()
    edit(box, "lantern")
    expect(box).to_have_attribute("aria-expanded", "false")
    found = submit("/api/v1/calls/conversations", "lantern")
    assert found["filter"]["words"] == [{"text": "lantern"}]
    expect(page).to_have_url(viewer.url + "#/calls?q=lantern")

    # Keep the document, as a normal navigation does. The two inputs share the schema request.
    page.goto(viewer.url + "#/messages")
    box = page.get_by_role("combobox", name="Words", exact=True)
    expect(box, "Messages Words has no query combobox").to_be_visible()
    edit(box, "check:pass", "junk Example note")
    choose("check:passed")
    query = "check:passed Example note"
    expect(box).to_have_value(query)
    found = submit("/api/v1/messages", query)
    assert found["filter"]["checks"] == ["passed"]
    expect(page.get_by_text("Example note 0", exact=True)).to_be_visible()
    expect(box).to_have_value(query)

    edit(box, 'tag:"Sample ', 'junk" check:passed')
    choose(tag)
    expect(box).to_have_attribute("data-replay-exclude", "")
    found = submit("/api/v1/messages", tag + " check:passed")
    assert found["filter"]["tags"] == [r"Sample \ marker (test)"]
    expect(box).to_have_value(tag + " check:passed")
    edit(box, "Example note")
    found = submit("/api/v1/messages", "Example note")
    assert found["filter"]["words"] == [{"text": "Example"}, {"text": "note"}]
    expect(page.get_by_text("Example note 0", exact=True)).to_be_visible()
    assert len(fields) == 1, "returning to Calls and moving to Messages should reuse the schema"


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=True)
