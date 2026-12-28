"""Compare blind sound and text choices, and control playback while typing a reference."""

import json
from zipfile import ZipFile

from playwright.sync_api import Page, expect

from tests.viewer.data import Recording, calls
from tests.viewer.test_search import transcribe
from tools.viewer.check_calls import keys, load
from tools.viewer.check_listening import heard
from tools.viewer.check_player import tone, until
from tools.viewer.check_search import prepare, settled, visit
from tools.viewer.run import Viewer

EDITS = True
SOUND = True
GROUP = "EX-TG-Compare"
READINGS = (
    "pack the red lantern before dusk and keep the spare cord dry",
    "pack the blue lantern and keep the spare cord dry until dawn",
)


def fixture(viewer: Viewer) -> None:
    made = Recording("compare", "EX-Receiver", calls.SIX, calls.CHANNEL)
    made.add("calls", "dmr", **calls.lamp(10, "compare", talkgroup=GROUP, seconds=8))
    load(viewer, made)
    key = keys(viewer)["ex-lamp-compare.mp3"]
    for model, text in zip(("example-a", "example-b"), READINGS, strict=True):
        transcribe(viewer, key, model, text)
    assert viewer.audio
    tone(viewer.audio / "ex-lamp-compare.mp3", 8)
    prepare(viewer)


def start(page: Page, viewer: Viewer, kind: str) -> None:
    visit(page, viewer, f"#/search?id=dmr-group::{GROUP}&kind=call")
    settled(page)
    page.get_by_role("button", name="Listening test", exact=True).click()
    page.get_by_role("combobox", name="Test", exact=True).select_option(kind)
    page.get_by_role("button", name="Start test", exact=True).click()
    heard(page, 3 if kind in ("sound", "ratings") else 1)


def switch(page: Page, previous: str, next_: str) -> None:
    outgoing = page.locator(f'audio[aria-label="Sound {previous}"]')
    incoming = page.locator(f'audio[aria-label="Sound {next_}"]')
    incoming.evaluate("""a => {
      delete window.atSwitch;
      a.addEventListener('playing', () => { window.atSwitch = a.currentTime; }, {once: true});
    }""")
    page.get_by_role("button", name=f"Play {next_}", exact=True).click()
    until(page, "() => Number.isFinite(window.atSwitch)")
    stopped = outgoing.evaluate("a => a.paused ? a.currentTime : -1")
    assert stopped >= 3, "Switching did not pause the previous version at the comparison point"
    assert abs(page.evaluate("window.atSwitch") - stopped) < 0.25, (
        "Switching restarted the clip instead of keeping the comparison point"
    )


def check(page: Page, viewer: Viewer) -> None:
    fixture(viewer)
    key = keys(viewer)["ex-lamp-compare.mp3"]
    visit(page, viewer, f"#/calls?item={key}")
    page.get_by_role("button", name="Add to queue", exact=True).click()
    expect(page.locator("#player")).to_be_visible()
    start(page, viewer, "sound")
    page.locator('audio[aria-label="Sound A"]').evaluate("a => { a.pause(); a.currentTime = 3.5; }")
    switch(page, "A", "B")
    page.evaluate("document.activeElement.blur()")
    sound = page.locator('audio[aria-label="Sound B"]')
    queue = page.locator("#player audio")
    expect(queue).to_have_js_property("paused", True)
    page.keyboard.press("Space")
    assert sound.evaluate("a => a.paused"), "Space did not pause the selected comparison"
    assert queue.evaluate("a => a.paused"), "Space started the queue during a comparison"
    page.keyboard.press("Space")
    expect(sound).to_have_js_property("paused", False)
    assert queue.evaluate("a => a.paused")
    switch(page, "B", "C")
    switch(page, "C", "A")

    start(page, viewer, "ratings")
    page.get_by_role("button", name="2 · B", exact=True).click()
    expect(page.get_by_role("heading", name="Which is clearest?")).to_be_visible()
    expect(page.get_by_text("Comfort: B", exact=True)).to_be_visible()

    start(page, viewer, "transcript")
    baseline = page.get_by_role("button", name="Best 1").locator("..").get_by_role("paragraph")
    peer = page.get_by_role("button", name="Best 2").locator("..").get_by_role("paragraph")
    if baseline.inner_text() == READINGS[0]:
        removed, added = ["red", "before", "dusk"], ["blue", "until", "dawn"]
    else:
        expect(baseline).to_have_text(READINGS[1])
        removed, added = ["blue", "until", "dawn"], ["red", "before", "dusk"]
    assert peer.locator("del").all_inner_texts() == removed
    assert peer.locator("ins").all_inner_texts() == added
    assert not page.get_by_text("example-a", exact=False).count()
    assert not page.get_by_text("example-b", exact=False).count()
    chosen = 1 if baseline.inner_text() == READINGS[0] else 2
    page.get_by_role("button", name=f"Exact {chosen}").click()
    page.get_by_text("Export benchmark", exact=True).click()
    page.get_by_role("combobox", name="Radio mode").select_option("dmr")
    with page.expect_download() as captured:
        page.get_by_role("link", name="Download benchmark ZIP").click()
    with ZipFile(captured.value.path()) as archive:
        record = json.loads(archive.read("manifest.jsonl"))
        assert record["text"] == READINGS[0]
        assert viewer.audio
        assert archive.read(record["audio"]) == (viewer.audio / "ex-lamp-compare.mp3").read_bytes()
    start(page, viewer, "words")
    box = page.get_by_role("textbox", name="What did you hear?")
    box.fill(READINGS[0])
    box.press("Control+Enter")
    expect(page.get_by_role("table", name="Totals")).to_be_visible()
    page.get_by_role("link", name="All tests").click()
    page.get_by_role("button", name="Show model leaderboard").click()
    board = page.get_by_role("table", name="Model leaderboard")
    row = board.get_by_role("row").filter(has_text="example-a")
    expect(row).to_contain_text("0.0% (0/12)")
    expect(row).to_contain_text("100.0% (1/1)")
    expect(board.get_by_role("row").filter(has_text="example-b")).to_contain_text("0.0% (0/1)")


def keyboard(page: Page, viewer: Viewer) -> None:
    fixture(viewer)
    visit(page, viewer, f"#/search?id=dmr-group::{GROUP}&kind=call")
    settled(page)
    viewer.tab_to(page, page.get_by_role("button", name="Listening test", exact=True))
    page.keyboard.press("Enter")
    viewer.tab_to(page, page.get_by_role("combobox", name="Test", exact=True))
    page.keyboard.press("t")  # Type the words
    viewer.tab_to(page, page.get_by_role("button", name="Start test", exact=True))
    page.keyboard.press("Enter")
    heard(page)
    box = page.get_by_role("textbox", name="What did you hear?")
    expect(box).to_be_focused()
    page.keyboard.type("pack the lantern")
    sound = page.locator("#view audio")
    sound.evaluate("a => { a.pause(); a.currentTime = 4.5; }")
    page.keyboard.press("Alt+ArrowLeft")
    assert sound.evaluate("a => a.paused && a.currentTime === 1.5")
    page.keyboard.press("Alt+ArrowLeft")
    assert sound.evaluate("a => a.currentTime") == 0
    expect(box).to_be_focused()
    expect(box).to_have_value("pack the lantern")

    speed = page.get_by_role("combobox", name="Playback speed", exact=True)
    viewer.tab_to(page, speed)
    for key, rate in (("End", 1.5), ("Home", 0.5)):
        page.keyboard.press(key)
        until(page, "rate => document.querySelector('#view audio').playbackRate === rate", arg=rate)
    viewer.tab_to(page, page.get_by_role("button", name="Rewind 3 seconds", exact=True))
    sound.evaluate("a => { a.currentTime = 6; }")
    page.keyboard.press("Enter")
    assert sound.evaluate("a => a.currentTime") == 3
    viewer.tab_to(page, box)
    page.keyboard.press("Control+Enter")
    viewer.tab_to(page, page.get_by_text("Answers in test order", exact=True))
    page.keyboard.press("Enter")
    row = page.locator("#view article")
    assert "red" in row.locator("ins").all_inner_texts()
    assert "blue" in row.locator("ins").all_inner_texts()
    key = keys(viewer)["ex-lamp-compare.mp3"]
    assert f"item={key}" in (row.get_by_role("link", name="Open call").get_attribute("href") or "")
    viewer.tab_to(page, row.get_by_role("button", name="Replay call"))
    page.keyboard.press("Enter")
    until(page, "document.querySelector('#view article audio').currentTime > 0")
    assert key in row.locator("audio").evaluate("a => a.currentSrc")
    viewer.tab_to(page, page.get_by_role("button", name="Promote verified references"))
    page.keyboard.press("Enter")
    undo = page.get_by_role("button", name="Undo corrections")
    expect(undo).to_be_visible()
    assert viewer.pg.execute(
        "SELECT key,value FROM viewer.correction WHERE field='transcript'"
    ).fetchall() == [(key, "pack the lantern")]
    viewer.tab_to(page, undo)
    page.keyboard.press("Enter")
    expect(page.get_by_text("Corrections undone.", exact=True)).to_be_visible()
    assert not viewer.pg.execute(
        "SELECT key FROM viewer.correction WHERE field='transcript'"
    ).fetchall()
