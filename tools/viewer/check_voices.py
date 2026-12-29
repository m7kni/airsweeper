"""Name and forget invented private profiles in a conversation, without any speech."""

from playwright.sync_api import expect

from tests.viewer.data import calls, voices
from tools.viewer.check_calls import keys, line, load
from tools.viewer.check_player import until
from tools.viewer.check_search import prepare, visit

EDITS = True


def _open(page, viewer):
    load(viewer, *calls.recordings())
    key = keys(viewer)["ex-night-early.mp3"]
    voices.prepare(viewer.pg)
    voices.seed(viewer.pg, key)
    prepare(viewer)
    page.clock.set_fixed_time(calls.DAY)
    visit(page, viewer, f"#/calls?item={key}")
    target = line(page, key)
    until(page, "document.querySelectorAll('.talk .voice').length === 2")
    expect(target).to_contain_text("speaker 2")
    return target


def check(page, viewer):
    target = _open(page, viewer)
    target.locator("summary").click()
    draft = target.get_by_label("Private voice name")
    draft.fill("Example violet")
    # Moving playback to the next call asks the conversation to redraw.
    page.evaluate("document.dispatchEvent(new CustomEvent('viewer:playing'))")
    expect(draft).to_be_visible()
    expect(draft).to_be_focused()
    expect(draft).to_have_value("Example violet")
    target.get_by_role("button", name="Save name").click()
    expect(target.locator("summary")).to_contain_text("Example violet")
    page.reload()
    expect(target.locator("summary")).to_contain_text("Example violet")
    page.get_by_text("Voice settings for this call", exact=True).click()
    page.get_by_role("button", name="451.100 MHz: on").click()
    expect(target.locator(".voice")).to_have_count(0)
    page.get_by_role("button", name="451.100 MHz: off").click()
    expect(target.locator("summary")).to_contain_text("Example violet")
    mode = page.get_by_role("button", name="nfm: on")
    mode.click()
    expect(target.locator(".voice")).to_have_count(0)
    page.get_by_role("button", name="nfm: off").click()
    expect(target.locator("summary")).to_contain_text("Example violet")
    target.locator("summary").click()
    target.get_by_role("button", name="Delete this profile").click()
    expect(target.locator("summary")).to_have_count(0)
    expect(target.locator(".voice")).to_have_count(2)
    expect(target).to_contain_text("Voice matching is off for this call.")
    page.reload()
    expect(target).to_contain_text("Voice matching is off for this call.")
    expect(target).not_to_contain_text("Example violet")
    page.get_by_text("Voice settings for this call", exact=True).click()
    assert viewer.pg.execute("SELECT count(*) FROM radio.voice_profile").fetchone() == (0,)
    page.get_by_role("button", name="Delete profiles on this channel").scroll_into_view_if_needed()


def keyboard(page, viewer):
    target = _open(page, viewer)
    viewer.tab_to(page, target.locator("summary"), most=240)
    page.keyboard.press("Enter")
    page.keyboard.press("Tab")
    page.keyboard.type("Example amber")
    page.keyboard.press("Enter")
    expect(target.locator("summary")).to_contain_text("Example amber")
    viewer.tab_to(page, page.get_by_text("Private voice profiles", exact=True), most=240)
    page.keyboard.press("Enter")
    page.keyboard.press("Tab")
    page.keyboard.press("Enter")
    expect(page.get_by_role("button", name="Compare voices: off")).to_be_visible()
    expect(target.locator(".voice")).to_have_count(0)
    page.keyboard.press("Enter")
    expect(target.locator("summary")).to_contain_text("Example amber")
