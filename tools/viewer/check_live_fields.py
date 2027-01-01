"""Empty alerts and statuses stay available without leaving space in the viewer."""

import re
from datetime import UTC, datetime

from playwright.sync_api import Locator, Page, expect

from tools.viewer.check_edits import activate
from tools.viewer.check_player import until
from tools.viewer.check_search import SEARCH, box, prepare, settled, visit
from tools.viewer.run import Viewer


def empty_live(node: Locator, name: str) -> None:
    expect(node).to_have_count(1)
    expect(node).to_have_text("")
    assert node.evaluate("node => node.checkVisibility()"), f"{name} is hidden while empty"
    assert re.match(r"- (alert|status)\b", node.aria_snapshot()), f"{name} is not in the ARIA tree"
    # Compare actual layout with the region removed from flow, including wrapped grid/flex children.
    assert node.evaluate("""node => {
      const parent = node.parentElement;
      const neighbours = [parent, ...[...parent.children].filter(other => other !== node)];
      const boxes = () => JSON.stringify(neighbours.map(other => other.getBoundingClientRect()));
      const before = boxes();
      node.style.display = 'none';
      const without = boxes();
      node.style.removeProperty('display');
      return before === without;
    }"""), f"{name} leaves space while empty"


def search(page: Page, viewer: Viewer, *, keys: bool) -> None:
    # Hold only the request's start; the real endpoint answers using the invented catalogue.
    page.add_init_script("""const request = window.fetch;
    window.fetch = async (url, options) => {
      if (new URL(url, location.href).pathname === '/api/v1/recordings/latest-night') {
        await new Promise(resolve => { window.releaseNight = resolve; });
      }
      if (options?.signal?.aborted) throw options.signal.reason;
      return request(url, options);
    };""")
    page.clock.set_fixed_time(datetime(2025, 10, 1, 12, tzinfo=UTC))
    visit(page, viewer)
    settled(page)
    query = box(page)
    problem = page.locator("#q-problem")
    empty_live(problem, "Search query alert")
    status = page.get_by_role("group", name="Time").get_by_role("status", include_hidden=True)
    empty_live(status, "Last recorded night status")
    preset = page.get_by_role("button", name="Last recorded night", exact=True)
    press = activate(page, viewer, keys)
    page.evaluate("""() => {
      window.watchFields = [...document.querySelectorAll('#q-problem, .presets [role=status]')];
    }""")
    press(preset)
    expect(status).to_have_text("Looking for a recorded night…")
    expect(preset).to_be_focused()
    until(page, "typeof window.releaseNight === 'function'")
    page.evaluate("() => { window.releaseNight(); delete window.releaseNight; }")
    expect(status).to_have_text("No recorded night was found.")
    expect(preset).to_be_enabled()
    expect(preset).to_be_focused()

    press(preset)
    expect(status).to_have_text("Looking for a recorded night…")
    until(page, "typeof window.releaseNight === 'function'")
    viewer.expected.add(f"400 for {SEARCH}")
    query.fill('example "word')
    query.press("Enter")
    expect(problem).to_have_text("This quote is not closed.")
    expect(query).to_be_focused()
    expect(query).to_have_accessible_description("This quote is not closed.")
    expect(query).to_have_attribute("aria-invalid", "true")
    page.evaluate("window.releaseNight()")
    empty_live(status, "Cancelled Last recorded night status")
    assert status.evaluate("node => node === window.watchFields[1]")
    assert problem.evaluate("node => node === window.watchFields[0]")
    assert (
        query.evaluate("node => node.value.slice(node.selectionStart, node.selectionEnd)")
        == '"word'
    )
    query.fill("example")
    query.press("Enter")
    settled(page)
    until(page, "location.hash.includes('q=example')")
    empty_live(problem, "Search alert after a corrected query")
    expect(query).not_to_have_attribute("aria-invalid", "true")


def calls_query(page: Page, viewer: Viewer, *, keys: bool) -> None:
    address = "#/calls" if keys else "#/calls?tab=calls"
    endpoint = "/api/v1/calls/conversations" if keys else SEARCH
    visit(page, viewer, address)
    settled(page)
    original = page.url
    query = page.get_by_role("searchbox", name="Search the calls", exact=True)
    problem = page.locator("#q-problem")
    empty_live(problem, "Calls query alert")
    problem.evaluate("node => { window.callsAlert = node; }")
    viewer.expected.add(f"400 for {endpoint}")
    if keys:
        viewer.tab_to(page, query)
    else:
        query.click()
    page.keyboard.insert_text('example "word')
    page.keyboard.press("Enter")
    expect(problem).to_have_text("This quote is not closed.")
    expect(problem).to_be_visible()
    expect(query).to_have_accessible_description("This quote is not closed.")
    expect(query).to_have_attribute("aria-invalid", "true")
    expect(query).to_be_focused()
    assert page.url == original
    assert problem.evaluate("node => node === window.callsAlert")

    # Hold only the corrected request. Inspect the old screen before the reply can replace it.
    page.evaluate(
        """path => {
      const request = window.fetch;
      window.fetch = async (url, options) => {
        if (new URL(url, location.href).pathname === path) {
          await new Promise(resolve => { window.releaseCallsQuery = resolve; });
        }
        return request(url, options);
      };
    }""",
        endpoint,
    )
    page.keyboard.press("ControlOrMeta+A")
    page.keyboard.insert_text("example")
    page.keyboard.press("Enter")
    until(page, "typeof window.releaseCallsQuery === 'function'")
    try:
        empty_live(problem, "Calls query alert during retry")
        assert problem.evaluate("node => node === window.callsAlert")
        expect(query).to_have_accessible_description("")
        assert query.get_attribute("aria-invalid") is None
        expect(query).to_be_focused()
        assert page.url == original
    finally:
        page.evaluate("window.releaseCallsQuery()")
    until(page, "location.hash.includes('q=example')")
    settled(page)
    empty_live(problem, "Calls query alert after retry")
    expect(query).to_have_value("example")
    # A successful submission opens a new address. The router focuses its heading.
    expect(page.get_by_role("heading", name="Calls and conversations", level=1)).to_be_focused()


def saved_search(page: Page, viewer: Viewer, *, keys: bool) -> None:
    example = "00000000-0000-4000-8000-000000000001"
    viewer.pg.execute(
        """INSERT INTO viewer.edit(kind,subject,source,value) VALUES
        ('saved_search',%s,'hand','{"name":"Example view","filters":{},"sort":null}')""",
        (example,),
    )
    visit(page, viewer, "#/tags?tab=saved")
    remove = page.get_by_role("button", name="Remove saved search Example view", exact=True)
    row = page.get_by_role("listitem").filter(has=remove)
    problem = row.get_by_role("alert", include_hidden=True)
    empty_live(problem, "Saved search removal alert")
    problem.evaluate("node => { window.savedAlert = node; }")
    endpoint = f"/api/v1/edits/saved-searches/{example}"
    viewer.expected.add(f"403 for {endpoint}")
    with page.expect_response(lambda reply: reply.url.endswith(endpoint)) as failure:
        activate(page, viewer, keys)(remove)
    assert failure.value.status == 403  # the disposable viewer is read only
    expect(problem).not_to_have_text("")
    expect(remove).to_be_focused()
    assert problem.evaluate("node => node === window.savedAlert")
    page.reload()
    empty_live(problem, "Saved search alert after relaunch")


def check(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    search(page, viewer, keys=False)
    saved_search(page, viewer, keys=False)
    calls_query(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    search(page, viewer, keys=True)
    saved_search(page, viewer, keys=True)
    calls_query(page, viewer, keys=True)
