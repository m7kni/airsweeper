"""Review possible channel, group and radio names in a disposable viewer."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import Locator, Page, expect

from airsweeper.viewer.edits import suggestions
from tests.viewer.data import calls
from tests.viewer.data.suggestions import CHANNEL, candidate, targets
from tools.viewer.check_calls import keys, load
from tools.viewer.check_search import prepare, visit
from tools.viewer.run import Viewer

EDITS = True


def start(viewer: Viewer, *earlier: dict) -> None:
    load(viewer, calls.recordings(*earlier)[0])
    prepare(viewer)
    groups, channel, radio = targets()
    groups["identity"] = "dmr-group::" + calls.GROUP
    radio["identity"] = "dmr-radio::EX-301"
    channel["candidates"][1]["against"] = ["Shared with <b>EX East</b>"]
    radio["candidates"].insert(0, candidate(None))
    quiet = [
        {
            "identity": f"dmr-radio::EX-Q{i}",
            "uses": 0,
            "frames": i,
            "candidates": [candidate(f"EX Quiet {i}") | {"source": "Example quiet review"}]
            + ([candidate(None) | {"source": "Example quiet review"}] if i == 0 else []),
        }
        for i in range(20)
    ]
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "invented.json"
        path.write_text(json.dumps({"version": 1, "suggestions": [radio, groups, channel, *quiet]}))
        path.chmod(0o600)
        suggestions.load(viewer.pg.info.dsn, path)


def tags_link(page: Page) -> Locator:
    return page.get_by_role("navigation", name="Main").get_by_role(
        "link", name="Tags and rules", exact=True
    )


def badge(page: Page, count: int) -> None:
    nav = tags_link(page)
    expect(nav).to_have_accessible_description(f"{count} open name suggestions")
    expect(nav.get_by_text(str(count), exact=True)).to_be_visible()


def check(page: Page, viewer: Viewer) -> None:
    visit(page, viewer, "#/tags?tab=names")
    expect(page.get_by_text("No open suggestions.")).to_be_visible()
    expect(tags_link(page)).to_have_accessible_description("")
    expect(tags_link(page)).to_have_text("Tags and rules")

    start(viewer, calls.lamp(140, "withheld", encrypted=True, status="encrypted-skip", file=""))
    call_keys = keys(viewer)
    calls.transcripts(viewer.pg, call_keys)
    item = "#/search?item=" + call_keys["ex-lamp-one.mp3"]
    visit(page, viewer, item)
    badge(page, 26)
    panel = page.get_by_role("complementary", name="Details")
    expect(panel.get_by_role("link", name="Possibly EX Lamps")).to_be_visible()
    expect(panel.get_by_role("link", name="Possibly a withheld listing")).to_be_visible()
    panel.get_by_role("link", name="Possibly EX Lantern").click()
    expect(page.get_by_role("heading", name="Possibly EX Lantern")).to_be_visible()
    expect(page.get_by_text("Same shift")).to_be_visible()
    expect(page.get_by_text("A shared channel")).to_be_visible()
    expect(page.get_by_text("Example notebook", exact=False).first).to_be_visible()
    expect(page.locator(".review-detail time[datetime]")).to_be_visible()
    expect(page.get_by_text(calls.WORDS)).to_have_count(0)
    page.get_by_text("Recent calls on this channel", exact=True).click()
    expect(page.get_by_text(calls.WORDS)).to_be_visible()
    expect(page.get_by_text("Transcript withheld.")).to_be_visible()
    page.get_by_role("button", name="Possibly EX Wick").click()
    expect(page.get_by_text("Shared with <b>EX East</b>")).to_be_visible()
    page.get_by_role("button", name="Edit", exact=True).click()
    page.get_by_role("textbox", name="Name", exact=True).fill("EX Yard")
    page.get_by_role("button", name="Save", exact=True).click()
    expect(page.get_by_role("table", name="Names")).to_contain_text("EX Yard")
    badge(page, 24)
    assert viewer.pg.execute("SELECT identity,name FROM viewer.name").fetchall() == [
        (CHANNEL, "EX Yard")
    ]
    page.get_by_role("table", name="Names").get_by_role("link", name="451.000 MHz · dmr").click()
    expect(page.get_by_label("From, in MHz")).to_have_value("451")
    expect(page.get_by_label("Below, in MHz")).to_have_value("451")
    visit(page, viewer, item)
    expect(panel).to_contain_text("EX Yard")
    expect(panel.get_by_role("link", name="Possibly EX Lantern")).to_have_count(0)
    visit(page, viewer, "#/identity?id=dmr-radio::EX-301")
    page.get_by_role("link", name="Possibly a withheld listing").click()
    expect(page.get_by_role("heading", name="Possibly a withheld listing")).to_be_visible()
    expect(page.get_by_role("button", name="Accept", exact=True)).to_have_count(0)
    page.get_by_role("button", name="Refuse", exact=True).click()
    # Let the refusal finish before navigating. Then verify that it survives a reload.
    next_name = page.get_by_role("heading", name="Possibly EX Desk")
    expect(next_name).to_be_visible()
    page.reload()
    expect(next_name).to_be_visible()
    page.get_by_role("button", name="Accept", exact=True).click()
    expect(page.get_by_role("table", name="Names")).to_contain_text("EX Desk")
    page.go_back()
    expect(page.get_by_text("EX Desk", exact=True).first).to_be_visible()
    expect(page.get_by_role("link", name="Possibly EX Desk")).to_have_count(0)

    visit(page, viewer, "#/tags?tab=names")
    queue = page.get_by_role("list", name="Open suggestions")
    page.get_by_role("textbox", name="Evidence source").fill("quiet review")
    page.get_by_label("Support level").select_option("context")
    page.get_by_role("button", name="Filter suggestions").click()
    expect(queue.get_by_role("button")).to_have_count(1)
    expect(page.get_by_role("heading", name="Possibly a withheld listing")).to_be_visible()
    badge(page, 22)
    page.get_by_label("Support level").select_option("")
    page.get_by_role("button", name="Filter suggestions").click()
    expect(queue.get_by_role("button")).to_have_count(20)
    queue.get_by_role("button", name="Possibly EX Quiet 0").click()
    page.get_by_role("button", name="Refuse shown candidates").click()
    dialog = page.get_by_role("dialog", name="Refuse shown candidates?")
    expect(dialog.get_by_role("button", name="Cancel")).to_be_focused()
    dialog.get_by_role("button", name="Refuse candidates").click()
    expect(queue.get_by_role("button")).to_have_count(19)
    expect(queue.get_by_role("button", name="Possibly EX Quiet 0")).to_have_count(0)
    badge(page, 20)
    assert viewer.pg.execute("SELECT count(*) FROM viewer.name_refusal").fetchone() == (3,)


def keyboard(page: Page, viewer: Viewer) -> None:
    start(viewer)
    visit(page, viewer, "#/tags?tab=names")
    badge(page, 26)
    viewer.tab_to(page, page.get_by_role("button", name="Collapse sidebar"))
    page.keyboard.press("Enter")
    expect(page.get_by_role("button", name="Expand sidebar")).to_be_focused()
    badge(page, 26)
    queue = page.get_by_role("list", name="Open suggestions")
    first = queue.get_by_role("button").first
    expect(first).to_contain_text("Possibly EX Lantern")
    viewer.tab_to(page, first)
    page.keyboard.press("End")
    expect(page.get_by_role("heading", name="Possibly EX Quiet 0")).to_be_visible()
    page.reload()
    expect(queue.get_by_role("button").last).to_be_in_viewport()
    viewer.tab_to(page, queue.get_by_role("button").last)
    page.keyboard.press("Home")
    expect(page.get_by_role("heading", name="Possibly EX Lantern")).to_be_visible()
    page.keyboard.press("ArrowRight")
    expect(page.get_by_role("heading", name="Possibly EX Wick")).to_be_visible()
    page.keyboard.press("ArrowDown")
    expect(page.get_by_role("heading", name="Possibly EX Lamps")).to_be_visible()
    page.keyboard.press("Enter")
    expect(page.get_by_role("textbox", name="Name", exact=True)).to_have_value("EX Lamps")
    page.keyboard.press("Enter")
    expect(page.get_by_role("table", name="Names")).to_contain_text("EX Lamps")
    badge(page, 25)
    next_row = queue.get_by_role("button").nth(1)
    expect(next_row).to_be_focused()
    expect(next_row).to_contain_text("Possibly a withheld listing")
    page.keyboard.press("u")
    expect(queue.get_by_role("button").nth(1)).to_contain_text("Possibly EX Lamps")
    badge(page, 26)
    assert viewer.pg.execute("SELECT name FROM viewer.name").fetchall() == []
    page.keyboard.press("Home")
    expect(page.get_by_role("heading", name="Possibly EX Lantern")).to_be_visible()
    page.keyboard.press("r")
    expect(page.get_by_role("button", name="Refuse", exact=True)).to_be_focused()
    page.keyboard.press("Enter")
    expect(first).to_contain_text("Possibly EX Wick")
    expect(first).to_be_focused()
    badge(page, 25)
