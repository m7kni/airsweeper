"""Use real keys to triage invented calls without overriding other controls."""

import hashlib
import re
from pathlib import Path

from playwright.sync_api import Page, expect

from airsweeper import listen_enhance
from tests.viewer.data import calls
from tools.viewer.check_calls import keys, load
from tools.viewer.check_listening import heard
from tools.viewer.check_player import play, player, reaches, shut, tone, where
from tools.viewer.check_search import prepare, settled, visit
from tools.viewer.check_shortcuts import activate, option, press
from tools.viewer.run import Viewer

COPIES = True
EDITS = True
SOUND = True


def check(page: Page, viewer: Viewer) -> None:
    load(viewer, *calls.recordings())
    prepare(viewer)
    key = keys(viewer)
    early, late = (key[f"ex-night-{name}.mp3"] for name in ("early", "late"))
    assert viewer.audio and viewer.copies
    for name in ("early", "late"):
        tone(viewer.audio / f"ex-night-{name}.mp3", 30)
    digest = hashlib.sha256((viewer.audio / "ex-night-early.mp3").read_bytes()).hexdigest()
    cleaned = listen_enhance._copy_path(Path(listen_enhance.SHA256, digest), viewer.copies)
    tone(cleaned, 30, pitch=700)
    cleaned.chmod(0o600)

    visit(page, viewer, "#/search")
    settled(page)
    bar = player(page)
    audio = bar.locator("audio")
    mute = bar.get_by_role("button", name="Mute", exact=True)
    copy = bar.get_by_role("button", name="Cleaned", exact=True)
    speed = bar.get_by_role("combobox", name="Speed", exact=True)
    seek = bar.get_by_role("slider", name="Place in the call")
    early_call = where(viewer, early)
    play(page, early_call, where(viewer, late))
    reaches(page, 0.3)
    initially_muted = mute.get_attribute("aria-pressed")
    press(page, "m")
    expect(mute, "m did not toggle the player mute").to_have_attribute("aria-pressed", "true")
    assert initially_muted == "false", "Mute did not expose its initial unpressed state"
    press(page, "m")
    expect(mute).to_have_attribute("aria-pressed", "false")

    press(page, ">")
    expect(speed).to_have_value("1.25")
    expect(audio).to_have_js_property("playbackRate", 1.25)
    press(page, "<")
    expect(speed).to_have_value("1")
    expect(audio).to_have_js_property("playbackRate", 1)

    original = audio.get_attribute("src")
    press(page, "c")
    expect(copy).to_have_attribute("aria-pressed", "true")
    expect(audio).to_have_attribute("data-source", re.compile(r"[?&]copy=cleaned(?:&|$)"))
    expect(audio).not_to_have_attribute("src", original or "")
    expect(audio).to_have_js_property("paused", False)
    press(page, "c")
    expect(copy).to_have_attribute("aria-pressed", "false")
    reaches(page, 0.3)

    press(page, "n")
    expect(bar.get_by_role("button", name="Queue: 2 of 2")).to_be_visible()
    expect(audio).to_have_js_property("paused", False)
    assert late in (audio.get_attribute("data-source") or "")
    press(page, "p")
    expect(bar.get_by_role("button", name="Queue: 1 of 2")).to_be_visible()
    reaches(page, 0.3)
    assert early in (audio.get_attribute("data-source") or "")

    press(page, "Space")
    expect(audio).to_have_js_property("paused", True)
    at = audio.evaluate("a => a.currentTime")
    press(page, ".")
    assert abs(audio.evaluate("a => a.currentTime") - at - 5) < 0.02
    press(page, ",")
    assert abs(audio.evaluate("a => a.currentTime") - at) < 0.02
    press(page, ",")
    expect(audio).to_have_js_property("currentTime", 0)
    press(page, "Space")
    reaches(page, 0.3)
    press(page, "Space")
    expect(audio).to_have_js_property("paused", True)
    at = audio.evaluate("a => a.currentTime")

    # The same keys are listed in help but cannot act through its open dialog.
    press(page, "?")
    help_dialog = page.get_by_role("dialog", name="Keyboard shortcuts")
    global_help = help_dialog.get_by_role("group", name="Across the viewer", exact=True)
    for key_name, action in (
        ("Space", "Play or pause"),
        ("n", "Next queued call"),
        ("p", "Previous queued call"),
        (",", "Seek back 5 seconds"),
        (".", "Seek forward 5 seconds"),
        ("m", "Mute or unmute"),
        ("c", "Switch between original and cleaned sound"),
        ("<", "Lower playback speed"),
        (">", "Raise playback speed"),
    ):
        row = global_help.locator("dl > div").filter(has=page.get_by_text(action, exact=True))
        expect(row.get_by_text(key_name, exact=True)).to_be_visible()
    plot_help = help_dialog.get_by_role("group", name="Workbench plot", exact=True)
    move_help = plot_help.locator("dl > div").filter(has=page.get_by_text("Move", exact=True))
    expect(move_help.get_by_text("m", exact=True)).to_be_visible()
    press(page, "m", ".", "n", ">", "c")
    expect(mute).to_have_attribute("aria-pressed", "false")
    expect(audio).to_have_js_property("currentTime", at)
    expect(speed).to_have_value("1")
    expect(copy).to_have_attribute("aria-pressed", "false")

    toggle = option(page)
    viewer.tab_to(page, toggle)
    press(page, "Space")
    expect(toggle).not_to_be_checked()
    shut(page)
    press(page, "Space", "m", "n", ".", "c", ">", "g", "c")
    expect(audio).to_have_js_property("paused", True)
    expect(audio).to_have_js_property("currentTime", at)
    expect(mute).to_have_attribute("aria-pressed", "false")
    expect(speed).to_have_value("1")
    expect(copy).to_have_attribute("aria-pressed", "false")
    assert page.evaluate("location.hash") == "#/search"

    viewer.tab_to(page, page.get_by_role("button", name="Keyboard shortcuts"))
    press(page, "Enter")
    viewer.tab_to(page, option(page))
    press(page, "Space")
    shut(page)
    press(page, "/")
    search = page.locator("#view input[type=search]")
    expect(search).to_be_focused()
    press(page, "n", "p", "m", "c", ",", ".", "<", ">", "Space")
    expect(search).to_have_value("npmc,.<> ")
    viewer.tab_to(page, seek, most=350)
    press(page, ".", "m", "Space")
    expect(seek).to_be_focused()
    expect(mute).to_have_attribute("aria-pressed", "false")
    expect(audio).to_have_js_property("currentTime", at)
    viewer.tab_to(page, mute)
    press(page, "Space")
    expect(mute).to_have_attribute("aria-pressed", "true")
    expect(audio).to_have_js_property("paused", True)
    press(page, "g", "c")
    expect(page.get_by_role("heading", name="Calls and conversations", exact=True)).to_be_visible()
    expect(copy).to_have_attribute("aria-pressed", "false")

    # The same-document jump keeps the queued player available while the plot owns M.
    _, recording = early_call.split()
    page.goto(f"{viewer.url}#/workbench?recording={recording}&key={early}")
    plot = page.get_by_role("group", name="Waterfall", exact=True)
    expect(plot).to_be_visible()
    viewer.tab_to(page, plot)
    tools = page.get_by_role("group", name="Pointer tool", exact=True)
    press(page, "z")
    expect(tools.get_by_role("button", name="Zoom box", exact=True)).to_have_attribute(
        "aria-pressed", "true"
    )
    press(page, "m")
    expect(tools.get_by_role("button", name="Move", exact=True)).to_have_attribute(
        "aria-pressed", "true"
    )
    expect(mute).to_have_attribute("aria-pressed", "true")
    expect(plot).to_be_focused()

    # A comparison owns C while the docked player still has a cleaned copy it could select.
    visit(page, viewer, "#/search?kind=call&type=nfm&from=2025-07-10T22:59Z&to=2025-07-10T23:01Z")
    settled(page)
    expect(copy).to_have_attribute("aria-disabled", "false")
    activate(page, viewer, page.get_by_role("button", name="Listening test", exact=True))
    activate(page, viewer, page.get_by_role("button", name="Start test", exact=True))
    heard(page, 3)
    press(page, "c")
    expect(page.get_by_role("button", name="Play C", exact=True)).to_have_attribute(
        "aria-pressed", "true"
    )
    expect(copy).to_have_attribute("aria-pressed", "false")
    expect(audio).to_have_js_property("paused", True)


keyboard = check
