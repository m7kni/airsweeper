"""What a result means, what can go in the queue and where an empty list can lead."""

import re

from playwright.sync_api import Page, expect

from tools.viewer.check_search import (
    arrive,
    prepare,
    settled,
    shown,
    stored,
    visit,
)
from tools.viewer.run import Viewer


def check(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    visit(page, viewer, "#/search?id=dmr-group::EX-TG7")
    settled(page)
    page.get_by_role("checkbox", name="Select all").check()
    actions = page.locator(".rbar .with")
    playable = stored(
        viewer, "EXISTS(SELECT FROM call c WHERE c.event_id=e.id AND c.mp3 IS NOT NULL)"
    )
    n = len(set(shown(page)) & set(playable))
    assert 1 < n < 50
    queue = actions.locator("[data-name=queue]").inner_text()
    reasons = page.locator(".rows .why").first.inner_text()
    assert str(n) in queue and "DMR talkgroup" in reasons and "dmr-group" not in reasons, (
        n,
        queue,
        reasons,
    )
    expect(page.locator(".active")).to_contain_text("DMR talkgroup EX-TG7")
    expect(actions.locator("[data-name=export]")).to_contain_text("50")
    visit(page, viewer, "#/calls?tab=calls&field.status=audio")
    expect(page.locator(".active")).to_contain_text("Decoded")
    visit(page, viewer, "#/search?kind=message")
    settled(page)
    page.locator(".pick input").first.check()
    expect(actions.locator("[data-name=queue]")).to_have_count(0)
    expect(actions.locator("[data-name=export]")).to_be_visible()


def keyboard(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    arrive(viewer, "still reading", "Another kettle")
    foot = page.locator(".foot")
    found = []
    empty = "from=2025-10-28T12:00Z&q=absentword"
    for query in (
        "search?id=example-sensor::EX-S0",
        "search?q=absentword",
        "search?" + empty,
        "calls?tab=calls&" + empty,
        "calls?" + empty,
    ):
        visit(page, viewer, "#/" + query)
        expect(foot.get_by_role("heading")).to_be_visible()
        expect(page.locator(".hidden-count")).to_have_attribute(
            "data-state", re.compile("exact|stale")
        )
        found.append(foot.inner_text())
    assert (
        "Show the routine frames" in found[0]
        and "Allow small spelling differences" in found[1]
        and "Clear all filters" in found[1]
        and all("Nothing was recorded" in text for text in found[2:])
        and "will appear" not in "".join(found)
    ), found
    foot.get_by_role("link", name="Last recorded night").press("Enter")
    expect(page).to_have_url(viewer.url + "#/home?night=2025-10-25")
    expect(page.get_by_role("heading", name="Home", level=1)).to_be_visible()
