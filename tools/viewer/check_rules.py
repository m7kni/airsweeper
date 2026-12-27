"""Make a rule from a real search of the invented evening, with and without a pointer."""

from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import Page, expect

from airsweeper import listen_search, listen_store
from tests.viewer import data
from tools.viewer.check_edits import activate
from tools.viewer.check_search import catch_up, prepare, settled, visit
from tools.viewer.run import Viewer

EDITS = True


def exercise(page: Page, viewer: Viewer, keys: bool) -> None:
    prepare(viewer)
    press = activate(page, viewer, keys)

    def button(label: str):
        return page.get_by_role("button", name=label, exact=True)

    def type_in(label: str, value: str) -> None:
        box = page.get_by_role("textbox", name=label)
        box.wait_for()
        if keys:
            viewer.tab_to(page, box)
            page.keyboard.type(value)
        else:
            box.fill(value)

    # Both rules predate the load. The first tag makes this routine frame searchable by word.
    for name, tag, query in (("Seed frames", "Seed", "kind:frame"), ("Archive", "Filed", "dmr")):
        visit(page, viewer, "#/rules?tab=new")
        type_in("Rule name", name)
        type_in("Tag to apply", tag)
        type_in("Search conditions", f"receiver:EX-New {query}")
        press(button("Preview"))
        expect(button("To add: 0")).to_be_visible()
        press(button("Save rule"))
        expect(page.get_by_role("link", name=f"Edit {name}")).to_be_visible()
    made = data.Recording("word", "EX-New", datetime(2025, 10, 26, 6, tzinfo=UTC), data.TRUNKED)
    made.heard("dmr", 1, decoded={"type": "control"})
    with TemporaryDirectory() as folder:
        path = Path(folder) / "frame.db"
        with listen_store.run(path, {}) as (db, run):
            listen_store.insert(db, run, data.AUDIO, made.rows, made.source)
        listen_search.sync(viewer.pg, path)
    catch_up(viewer)
    visit(page, viewer, "#/search?tag=Filed&q=dmr")
    settled(page)
    expect(page.locator("#view .count")).to_have_text("1 item")

    visit(page, viewer, "#/search?kind=message&type=pocsag&check=failed")
    settled(page)
    expect(page.locator("#view .count")).to_have_text("15 items")
    press(button("Make a rule"))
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
    expect(removed.nth(shown)).to_be_focused()
    expect(button("To remove: 330")).to_be_visible()
    expect(save).to_be_enabled()


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, True)
