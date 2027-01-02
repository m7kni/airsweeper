"""Compare invented receptions, hear the chosen call and separate two messages."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from playwright.sync_api import Page, expect

from tests.viewer.data import calls
from tools.viewer.check_calls import begin, line, load
from tools.viewer.check_player import AUDIO, place, player, press, reaches, tone, until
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
    assert viewer.audio
    for name in ("ex-lamp-two.mp3", "ex-lamp-copy.mp3"):
        tone(viewer.audio / name, 8)
    page.locator(".talk").get_by_role("button", name="Play copy").click()
    reaches(page, 0.3)
    assert copy in page.evaluate(f"{AUDIO}.dataset.source")
    row = box.get_by_role("group").filter(has_text="(open)")
    row.get_by_role("button", name="Play").click()
    reaches(page, 1.2)
    switch = player(page).get_by_role("combobox", name="Switch reception")
    before = place(page)
    other = keys["ex-lamp-two.mp3"]
    switch.select_option(label="EX-Receiver-1 · 451.000 MHz")
    until(page, f"{AUDIO}.dataset.source?.includes('{other}') && {AUDIO}.readyState >= 2")
    assert before <= place(page) < before + 1
    press(page, "Pause")
    stopped = place(page)
    switch.select_option(label="EX-Receiver-2 · 451.000 MHz")
    press(page, "Resume")
    until(page, f"{AUDIO}.dataset.source?.includes('{copy}') && {AUDIO}.readyState >= 2")
    assert stopped <= place(page) < stopped + 1
    row.get_by_role("button", name="Prefer").click()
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
    transcript(page, viewer, keys["ex-lamp-three.mp3"], keys["ex-lamp-one.mp3"])
    visit(page, viewer, f"#/calls?item={keys['ex-tuned-first-400.mp3']}")
    expect(box).to_contain_text("1 reception, 1 transmission")
    expect(box).to_contain_text("3 tunings in 1 recording")
    box.get_by_role("link", name="451.1009 MHz").click()
    expect(page).to_have_url(re.compile(keys["ex-tuned-first-900.mp3"]))
    box.get_by_role("button", name="Prefer tuning 451.1009 MHz").click()
    expect(box).to_contain_text("Your choice")
    box.scroll_into_view_if_needed()


def transcript(page: Page, viewer: Viewer, key: str, neighbour: str) -> None:
    """Seek a timed turn, correct and undo, then play the regrouped conversation."""
    assert viewer.audio
    tone(viewer.audio / "ex-lamp-three.mp3", 10)
    parts = [
        {"start": 0, "end": 3, "text": "bring the lantern"},
        {"start": 4, "end": 9, "text": "to EX-Mill"},
    ]
    viewer.pg.execute(
        "UPDATE transcript SET segments=%s WHERE event_key=%s", (json.dumps(parts), key)
    )
    viewer.pg.execute("""INSERT INTO transcript_model(model,version,settings,run_started,source)
        VALUES('model-b','1','{}',now(),'example')""")
    viewer.pg.execute(
        """INSERT INTO transcript(event_key,model,version,state,text,attempts,priority,settings,
            run_started,source,digest) VALUES(%s,'model-b','1','done','bring a lantern to EX-Mill',
            1,2,'{}',now(),'example','example')""",
        (key,),
    )
    visit(page, viewer, f"#/calls?item={key}")
    turn = line(page, key)
    target = turn.get_by_role("button", name="to EX-Mill")
    target.click()
    expect(target).to_have_attribute("aria-current", "true")
    assert 4 <= place(page) < 6
    press(page, "Pause")
    if folder := os.getenv("PLAYER_SHOTS"):
        page.screenshot(path=Path(folder) / f"turn-{viewer.theme}.png")
    expect(page.locator("#panel .said mark")).to_have_text(["the", "a"])
    turn.get_by_role("button", name="Edit transcript").click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_role("textbox").fill("carry the lantern")
    dialog.get_by_role("button", name="Save").click()
    saved = page.locator("#panel .corrected")
    expect(saved).to_contain_text("carry the lantern")
    page.locator("#toast").get_by_role("button", name="Undo").click()
    expect(saved).to_have_count(0)
    expect(turn).to_contain_text("bring the lantern")

    visit(page, viewer, f"#/calls?item={neighbour}")
    expect(line(page, neighbour)).to_have_attribute("aria-current", "true")
    turn.get_by_role("button", name="Edit transcript").click()
    dialog.get_by_role("textbox").fill("carry another lantern")
    dialog.get_by_role("button", name="Save").click()
    expect(turn, "The neighbouring correction did not appear").to_contain_text(
        "carry another lantern"
    )
    expect(turn).to_contain_text("bring the lantern")
    page.locator("#toast").get_by_role("button", name="Undo").click()
    expect(turn).not_to_contain_text("carry another lantern")
    load(viewer)
    page.reload()
    page.locator("#panel").get_by_role("button", name="Play conversation", exact=True).click()
    expect(player(page)).to_contain_text("Queue: 1 of 3")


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
    # Reloading the Search screen redraws its Kind filters before they can be measured.
    expect(signals).to_be_visible()
    expect(frames).to_be_visible()
    # Scrolling Details can bring either target right up against the sticky header.
    for target in (signals, frames):
        bounds = target.bounding_box()
        assert bounds and min(bounds["width"], bounds["height"]) >= 24, (
            f"Undersized Kind filter: {bounds}"
        )

    keys = begin(page, viewer)
    copy = keys["ex-lamp-copy.mp3"]
    assert viewer.audio
    tone(viewer.audio / "ex-lamp-copy.mp3", 8)
    visit(page, viewer, f"#/calls?id=dmr-group::{calls.GROUP}&item={copy}")
    play = box.get_by_role("group").filter(has_text="(open)").get_by_role("button", name="Play")
    viewer.tab_to(page, play, most=250)
    page.keyboard.press("Enter")
    reaches(page, 0.3)
    assert copy in page.evaluate(f"{AUDIO}.dataset.source")
    expect(play).to_be_focused()
    if folder := os.getenv("PLAYER_SHOTS"):
        page.screenshot(path=Path(folder) / f"play-copy-{viewer.theme}.png")
