"""Follow invented calls, queue the originals and share an explicit mark across profiles."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from playwright.sync_api import Page, expect

from tests.viewer.data import Recording, calls
from tools.viewer.check_calls import begin, load
from tools.viewer.check_player import open_queue, queue, shut
from tools.viewer.check_search import catch_up, settled, visit
from tools.viewer.run import Viewer, _watch

EDITS = True
SOUND = True


def check(page: Page, viewer: Viewer) -> None:
    begin(page, viewer)
    visit(page, viewer, f"#/calls?id=dmr-group::{calls.GROUP}")
    page.get_by_role("button", name="Follow", exact=True).click()
    page.keyboard.insert_text("Lamp group")
    page.keyboard.press("Enter")
    expect(page.get_by_role("link", name="EX-302")).to_be_visible()
    expect(page.get_by_text("New", exact=True)).to_have_count(4)
    page.get_by_role("button", name="Queue unheard calls").click()
    open_queue(page)
    expect(queue(page)).to_have_count(3)
    assert [text.split(",")[0] for text in queue(page).locator("b").all_inner_texts()] == [
        "EX-301",
        "EX-302",
        "EX-301",
    ]
    shut(page)
    browser = page.context.browser
    assert browser
    with browser.new_context(color_scheme=viewer.theme) as context:
        faults = _watch(context, viewer.url, viewer.expected)
        second = context.new_page()
        visit(second, viewer, "#/home")
        second.get_by_role("link", name="Open Following").click()
        expect(second.get_by_text("New", exact=True)).to_have_count(4)
        second.get_by_role("button", name="Mark all as seen").click()
        expect(second.get_by_text("Nothing unseen.")).to_be_visible()
        assert not faults, faults
    page.reload()
    expect(page.get_by_text("Nothing unseen.")).to_be_visible()
    late = Recording("behind", "EX-Receiver-3", calls.SIX - timedelta(hours=1), calls.CHANNEL)
    late.add("calls", "dmr", **calls.lamp(10, "behind", source="EX-303", file=""))
    load(viewer, late)
    page.get_by_role("button", name="Refresh", exact=True).click()
    expect(page.get_by_role("listitem").filter(has_text="Imported late")).to_have_count(1)
    expect(page.get_by_text("New", exact=True)).to_have_count(0)
    expect(page.get_by_role("button", name="Queue unheard calls")).to_be_disabled()


def keyboard(page: Page, viewer: Viewer) -> None:
    begin(page, viewer)
    recent = Recording(
        "recent", "EX-Receiver-3", datetime.now(UTC) - timedelta(days=1), calls.CHANNEL
    )
    recent.add("calls", "dmr", **calls.lamp(10, "zero", source="EX-301"))
    load(viewer, recent)
    catch_up(viewer)
    visit(page, viewer, f"#/search?id=dmr-radio::EX-301&freq={calls.CHANNEL}")
    settled(page)
    viewer.tab_to(page, page.get_by_role("button", name="Save this search"))
    page.keyboard.press("Enter")
    page.keyboard.insert_text("Lamp radio")
    page.keyboard.press("Enter")
    expect(page.locator("#toast")).to_contain_text("Search saved")
    visit(page, viewer, "#/tags?tab=saved")
    viewer.tab_to(page, page.get_by_role("button", name="Follow saved search Lamp radio"))
    page.keyboard.press("Enter")
    page.keyboard.press("Enter")
    expect(page.get_by_text("New", exact=True)).to_have_count(3)
    viewer.tab_to(page, page.get_by_role("button", name="Queue unheard calls"))
    page.keyboard.press("Enter")
    expect(page.locator("#player")).to_contain_text("EX-301")
    expect(page.get_by_text("New", exact=True)).to_have_count(3)
