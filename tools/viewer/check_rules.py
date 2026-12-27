"""Make a rule from a real search of the invented evening, with and without a pointer."""

from playwright.sync_api import Page, expect

from tools.viewer.check_edits import activate
from tools.viewer.check_search import prepare, settled, visit
from tools.viewer.run import Viewer

EDITS = True


def exercise(page: Page, viewer: Viewer, keys: bool) -> None:
    prepare(viewer)
    visit(page, viewer, "#/search?kind=message&type=pocsag&check=failed")
    settled(page)
    expect(page.locator("#view .count")).to_have_text("15 items")
    press = activate(page, viewer, keys)

    def button(label: str):
        return page.get_by_role("button", name=label, exact=True)

    press(button("Make a rule"))

    def type_in(label: str, value: str) -> None:
        box = page.get_by_role("textbox", name=label)
        box.wait_for()
        if keys:
            viewer.tab_to(page, box)
            page.keyboard.type(value)
        else:
            box.fill(value)

    type_in("Rule name", "Check messages")
    type_in("Tag to apply", "Investigate")
    save = button("Save rule")
    expect(save).to_be_disabled()
    press(button("Preview"))
    expect(button("To add: 15")).to_be_visible()
    examples = page.get_by_role("list", name="To add")
    expect(examples.get_by_role("link")).to_have_count(15)
    expect(save).to_be_enabled()
    press(button("Remove Check failed"))
    expect(button("To add: 15")).to_have_count(0)
    expect(examples).to_have_count(0)
    expect(save).to_be_disabled()
    press(button("Preview"))
    expect(save).to_be_enabled()
    expect(button("To add: 330")).to_be_visible()
    type_in("Search conditions", "check:failed")
    expect(save).to_be_disabled()
    expect(examples).to_have_count(0)
    page.keyboard.press("ControlOrMeta+a")
    page.keyboard.press("Backspace")
    press(button("Preview"))
    expect(button("To add: 330")).to_be_visible()
    press(save)
    press(page.get_by_role("link", name="Edit Check messages"))
    expect(save).to_be_disabled()
    press(button("Preview"))
    expect(button("To add: 0")).to_be_visible()
    expect(button("Already tagged: 330")).to_be_visible()
    expect(save).to_be_enabled()
    press(page.get_by_role("checkbox", name="Apply this rule"))
    expect(save).to_be_disabled()
    expect(button("To add: 0")).to_have_count(0)
    press(button("Preview"))
    removed = page.get_by_role("list", name="To remove").get_by_role("link")
    expect(removed.first).to_be_visible()
    shown = removed.count()
    press(button("Show more"))
    expect(removed.nth(shown)).to_be_visible()
    expect(button("To remove: 330")).to_be_visible()
    expect(save).to_be_enabled()


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, True)
