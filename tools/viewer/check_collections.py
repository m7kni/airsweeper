"""Build an ordered list, reopen its link, and export the written evidence."""

from __future__ import annotations

import json

from playwright.sync_api import Page, expect

from tools.viewer.check_catalogue import saved, viewer_settings
from tools.viewer.check_search import prepare, stored, visit
from tools.viewer.run import Viewer

EDITS = True
__all__ = ["viewer_settings"]


def check(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    entry = saved(viewer)
    visit(page, viewer, "#/collections")
    page.get_by_role("button", name="New collection").click()
    page.get_by_label("Collection name").fill("Evening checks")
    page.get_by_role("button", name="Create", exact=True).click()
    expect(page.get_by_role("heading", name="Evening checks")).to_be_visible()
    address = page.url
    key = stored(viewer, "e.kind='message'")[0]
    for url, evidence, verdict in [
        (f"#/search?item={key}", "Checked the bits", "true"),
        (f"#/catalogue?entry={entry}", "Only a pattern", "false"),
    ]:
        visit(page, viewer, url)
        page.get_by_role("button", name="Add to collection").click()
        page.get_by_role("combobox", name="Collection", exact=True).select_option(index=1)
        page.get_by_label("Written evidence").fill(evidence)
        page.get_by_role("combobox", name="Verification").select_option(verdict)
        page.get_by_role("dialog").get_by_role("button", name="Save").click()
        expect(page.get_by_text(evidence, exact=True)).to_be_visible()
        assert page.url == address
    page.get_by_role("button", name="Move up").last.click()
    rows = page.locator("main ol > li")
    expect(rows.first).to_contain_text("Only a pattern")
    expect(rows.first.get_by_role("button", name="Move down")).to_be_focused()
    page.get_by_role("button", name="Share link").click()
    shared = page.get_by_label("Collection link").input_value()
    assert shared == address
    page.keyboard.press("Escape")
    page.reload()
    expect(rows.first).to_contain_text("Only a pattern")
    page.get_by_role("link", name="Unverified (1)").click()
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text("Only a pattern")
    expect(rows.first.locator("audio")).to_have_count(1)
    with page.expect_download() as download:
        page.get_by_role("link", name="Export JSON").click()
    result = json.loads(download.value.path().read_bytes())
    assert [one["evidence"] for one in result["items"]] == ["Only a pattern", "Checked the bits"]
    assert result["items"][1]["key"] == key
    assert result["records"][0]["examples"][0]["files"]["audio"]


def keyboard(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    entry = saved(viewer)
    visit(page, viewer, f"#/catalogue?entry={entry}")

    def activate(name: str) -> None:
        target = page.get_by_role("button", name=name, exact=True)
        target.wait_for()
        viewer.tab_to(page, target)
        page.keyboard.press("Enter")

    activate("Add to collection")
    expect(page.get_by_label("Collection name")).to_be_focused()
    page.keyboard.type("Keyboard list")
    page.keyboard.press("Tab")
    page.keyboard.type("Initial note")
    activate("Save")
    expect(page.get_by_text("Initial note")).to_be_visible()
    activate("Edit evidence")
    page.keyboard.press("ControlOrMeta+a")
    page.keyboard.type("Second note")
    activate("Save")
    expect(page.get_by_text("Second note")).to_be_visible()
    activate("Remove")
    page.keyboard.press("Tab")
    page.keyboard.press("Enter")
    expect(page.locator("main ol > li")).to_have_count(0)
    page.keyboard.press("u")
    expect(page.get_by_text("Second note")).to_be_visible()
