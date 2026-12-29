"""Build an ordered list, reopen its link, and export the written evidence."""

from __future__ import annotations

import json
import zipfile

from playwright.sync_api import Page, expect

from tools.viewer.check_catalogue import saved, viewer_settings
from tools.viewer.check_edits import shot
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
    key = stored(
        viewer,
        "e.kind='message' AND e.protocol_id NOT IN (SELECT id FROM protocol WHERE name='pocsag')",
    )[0]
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

    visit(page, viewer, f"#/catalogue?entry={entry}")
    page.get_by_role("button", name="Match to item").first.click()
    dialog = page.get_by_role("dialog", name="Match this example")
    dialog.get_by_label("Search items").fill("type:pocsag")
    dialog.get_by_role("button", name="Find items").click()
    dialog.get_by_role("radio").first.check()
    shot(page, viewer, "picker", False)
    chosen = dialog.get_by_role("link", name="Inspect item").first.get_attribute("href")
    assert chosen
    dialog.get_by_role("button", name="Confirm match").click()
    expect(page.get_by_role("link", name="Open matched item")).to_have_attribute("href", chosen)

    visit(page, viewer, "#/catalogue?entry=type:dmr")
    page.get_by_role("button", name="Add to collection").click()
    page.get_by_role("combobox", name="Collection", exact=True).select_option(index=1)
    page.get_by_role("dialog").get_by_role("button", name="Save").click()
    expect(rows).to_have_count(3)
    expect(rows.last.get_by_role("link").first).to_have_attribute(
        "href", "#/catalogue?entry=type%3Admr"
    )
    rows.last.get_by_role("button", name="Set position").click()
    page.get_by_label("Position", exact=True).fill("1")
    page.get_by_role("dialog").get_by_role("button", name="Save").click()
    expect(rows.nth(1)).to_contain_text("Only a pattern")
    shot(page, viewer, "collection", False)
    with page.expect_download() as markdown:
        page.get_by_role("link", name="Export Markdown").click()
    text = markdown.value.path().read_text()
    assert text.index("type:dmr") < text.index("Only a pattern") < text.index("Checked the bits")
    with page.expect_download() as archive:
        page.get_by_role("link", name="Export ZIP").click()
    with zipfile.ZipFile(archive.value.path()) as bundle:
        assert set(bundle.namelist()) == {"collection.md", "collection.json"}
        assert bundle.read("collection.md").decode() == text
        assert len(json.loads(bundle.read("collection.json"))["items"]) == 3
    # Start dragging on the number before crossing another draggable row.
    start = rows.first.locator("strong").first.bounding_box()
    end = rows.last.locator("strong").first.bounding_box()
    assert start and end
    page.mouse.move(start["x"] + 2, start["y"] + 2)
    page.mouse.down()
    page.mouse.move(start["x"] + 12, start["y"] + 2, steps=5)
    page.mouse.move(end["x"] + 2, end["y"] + 2, steps=20)
    page.mouse.up()
    expect(rows.first).to_contain_text("Only a pattern")
    expect(rows.last.get_by_role("link").first).to_have_attribute(
        "href", "#/catalogue?entry=type%3Admr"
    )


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
