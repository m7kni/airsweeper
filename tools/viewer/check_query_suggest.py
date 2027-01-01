"""Complete a search condition at the caret through the real viewer and its API."""

from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Locator, Page, expect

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
    with page.expect_response(
        lambda reply: (
            urlsplit(reply.url).path == "/api/v1/search"
            and parse_qs(urlsplit(reply.url).query).get("q") == [tag + " check:passed"]
        )
    ) as reply:
        page.keyboard.press("Enter")
    assert reply.value.ok, reply.value.text()
    assert reply.value.json()["filter"]["tags"] == [r"Sample \ marker (test)"]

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


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=True)
