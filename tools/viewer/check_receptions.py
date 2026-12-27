"""Compare invented receptions, hear the chosen call and separate two messages."""

from __future__ import annotations

import re

from playwright.sync_api import Page, expect

from tests.viewer.data import calls
from tools.viewer.check_calls import begin, load
from tools.viewer.check_search import count, prepare, stored, visit
from tools.viewer.run import Viewer

EDITS = True
SOUND = True


def check(page: Page, viewer: Viewer) -> None:
    load(viewer, calls.tuned())
    keys = begin(page, viewer)
    [(copy, recording)] = viewer.pg.execute(
        """SELECT e.event_key,r.uid FROM conversation_members m
        JOIN event e ON e.id=m.call JOIN recording r ON r.id=e.recording_id
        WHERE m.copy_of IS NOT NULL AND e.event_key IN (%s,%s)""",
        (keys["ex-lamp-two.mp3"], keys["ex-lamp-copy.mp3"]),
    ).fetchall()
    visit(page, viewer, f"#/calls?item={copy}&rec={recording.hex}")
    box = page.get_by_role("group", name="Compare receptions")
    expect(box).to_contain_text("2 receptions, 1 transmission")
    box.get_by_text("(open)").locator("..").get_by_role("button").click()
    expect(box).to_contain_text("Your choice")
    page.reload()
    expect(box).to_contain_text("Your choice")
    page.evaluate("document.addEventListener('viewer:play', e => window.queue = e.detail.calls)")
    with page.expect_request(lambda r: f"/{copy}/audio?recording={recording.hex}" in r.url):
        page.locator("#panel").get_by_role("button", name="Play conversation", exact=True).click()
    assert [c["key"] for c in page.evaluate("window.queue")] == [
        keys["ex-lamp-one.mp3"],
        copy,
        keys["ex-lamp-three.mp3"],
    ]
    visit(page, viewer, f"#/calls?item={keys['ex-tuned-first-400.mp3']}")
    expect(box).to_contain_text("1 reception, 1 transmission")
    expect(box).to_contain_text("3 tunings in 1 recording")
    box.get_by_role("link", name="451.1009 MHz").click()
    expect(page).to_have_url(re.compile(keys["ex-tuned-first-900.mp3"]))
    box.get_by_role("button", name="Prefer tuning 451.1009 MHz").click()
    expect(box).to_contain_text("Your choice")
    box.scroll_into_view_if_needed()


def keyboard(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    frame, source = viewer.pg.execute("""SELECT e.event_key,r.uid FROM event e
        JOIN recording r ON r.id=e.recording_id WHERE e.kind='frame' ORDER BY e.id LIMIT 1""").fetchone()
    visit(page, viewer, f"#/search?routine=yes&item={frame}&rec={source.hex}")
    expect(page.locator("#panel")).to_contain_text("Raw frame counts")
    signals = page.get_by_role("checkbox", name="Unknown signals", exact=True)
    frames = page.get_by_role("checkbox", name="Routine frames", exact=True)
    page.keyboard.press("/")
    viewer.tab_to(page, signals)
    page.keyboard.press("Space")
    expect(count(page)).to_have_text(f"{len(stored(viewer, "e.kind='signal'"))} items")
    expect(signals).to_be_checked()
    page.keyboard.press("Tab")
    expect(frames).to_be_focused()
    page.keyboard.press("Space")
    both = stored(viewer, "e.kind IN ('signal','frame')")
    expect(count(page)).to_have_text(f"{len(both)} items")
    expect(frames).to_be_checked()
    key, recording = (
        viewer.pg.execute("""SELECT e.event_key,r.uid FROM document d JOIN event e ON e.id=d.event_id
        JOIN recording r ON r.id=e.recording_id WHERE d.text='Heard twice 0' ORDER BY r.uid LIMIT 1""").fetchone()
    )
    visit(page, viewer, f"#/search?q=Heard&item={key}&rec={recording.hex}")
    box = page.get_by_role("group", name="Compare receptions")
    expect(box).to_contain_text("Likely copies")
    button = box.get_by_role("button", name="Keep separate")
    viewer.tab_to(page, button, most=250)
    page.keyboard.press("Enter")
    expect(box).to_contain_text("2 receptions, 2 transmissions")
    page.reload()
    expect(box).to_contain_text("2 receptions, 2 transmissions")
    box.scroll_into_view_if_needed()
    # Scrolling Details can bring either target right up against the sticky header.
    for target in (signals, frames):
        bounds = target.bounding_box()
        assert bounds and min(bounds["width"], bounds["height"]) >= 24, (
            f"Undersized Kind filter: {bounds}"
        )
