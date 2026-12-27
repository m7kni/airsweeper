"""Read stored calls with neither the live service nor any file folders configured.

check_export covers downloads with a private output folder but no media share.
Here even that folder is absent, and the viewer only has read access.
"""

from __future__ import annotations

from playwright.sync_api import Page, expect

from tools.viewer.check_edits import activate
from tools.viewer.check_search import count, prepare, rows, settled, shown, stored, visit
from tools.viewer.run import Viewer


def exercise(page: Page, viewer: Viewer, keys: bool) -> None:
    prepare(viewer)
    press = activate(page, viewer, keys)
    visit(page, viewer, "#/tags")
    expect(page.get_by_text("No tags yet", exact=True)).to_be_visible()
    press(page.get_by_role("link", name="Automatic rules"))
    expect(page.get_by_text("No automatic rules yet", exact=True)).to_be_visible()
    expect(page.get_by_text("Editing is not set up.")).to_be_visible()
    assert page.evaluate("fetch('/api/v1/health').then(r => r.json())")["files"] == {}

    # A file was stored for these calls. Losing the share must not lose the calls.
    since = "2025-10-25T23:50Z"
    wanted = stored(
        viewer, "e.t >= %s AND e.id IN (SELECT event_id FROM call WHERE mp3 IS NOT NULL)", since
    )
    assert wanted
    for route in ("#/search?kind=call", "#/calls?tab=calls"):
        visit(page, viewer, f"{route}&has=audio&from={since}")
        settled(page)
        expect(count(page)).to_have_text(f"{len(wanted)} items")
        assert shown(page) == wanted

    press(rows(page).first)
    panel = page.locator("#panel")
    expect(panel).to_contain_text("EX-TG7")
    press(panel.locator("summary", has_text="Stored data"))
    expect(
        panel.get_by_text("No folder is set for the place where this file was stored.")
    ).to_be_visible()
    expect(panel.get_by_role("link", name="Open the audio")).to_have_count(0)
    for label in ("Raw samples", "Stored spectrum"):
        part = panel.locator("dl > div", has=page.get_by_text(label, exact=True))
        expect(part).to_contain_text("No folder for clips and spectrums")


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, True)
