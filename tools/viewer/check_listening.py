"""Blind comparisons, progress across reloads and a reference made entirely by keyboard."""

from __future__ import annotations

import json

from playwright.sync_api import Page, expect

from tests.viewer.data import calls
from tests.viewer.test_search import transcribe
from tools.viewer.check_calls import begin
from tools.viewer.check_player import until
from tools.viewer.check_search import catch_up, settled, visit
from tools.viewer.check_shortcuts import activate, close_help, help_button, option
from tools.viewer.run import Viewer

EDITS = True
SOUND = True


def prepare(page: Page, viewer: Viewer) -> None:
    keys = begin(page, viewer)
    for name in ("one", "two", "three"):
        key = keys[f"ex-lamp-{name}.mp3"]
        if name == "one":  # This fixture starts with a failed run. Give it a successful retry.
            viewer.pg.execute(
                """UPDATE radio.transcript SET text=%s,state='done',failure=NULL,
                attempts=attempts+1 WHERE event_key=%s AND model='model-a'""",
                (calls.WORDS, key),
            )
        elif name == "two":
            transcribe(viewer, key, "model-a", calls.WORDS)
        transcribe(viewer, key, "model-b", "Bring the lantern")
    # These transcript writes now invalidate the search rows immediately.
    # Finish the fixture before taking the comparison's fixed search snapshot.
    catch_up(viewer)
    visit(page, viewer, f"#/search?id=dmr-group::{calls.GROUP}&kind=call")
    settled(page)


def heard(page: Page, number: int = 1) -> None:
    until(
        page,
        """n => {
          const sounds = [...document.querySelectorAll('#view audio')];
          return sounds.length === n && sounds.every(a => a.readyState >= 2 && a.duration > 0);
        }""",
        arg=number,
        timeout=15,
    )


def check(page: Page, viewer: Viewer) -> None:
    prepare(page, viewer)
    button = lambda name: page.get_by_role("button", name=name, exact=True)
    page.get_by_role("checkbox", name="Select all", exact=False).first.check()
    button("Listening test").click()
    page.get_by_label("Number of calls").fill("2")
    page.get_by_label("Name (optional)").fill("Lantern")
    button("Start test").click()
    heard(page)
    screen = page.locator("#view")
    expect(screen).not_to_contain_text("model-a")
    expect(screen).not_to_contain_text("model-b")
    expect(screen).to_contain_text("bring the lantern")
    button("Exact 1").click()
    expect(screen).to_contain_text("Call 2 of 2")
    page.reload()
    heard(page)
    expect(screen).to_contain_text("Call 2 of 2")
    page.get_by_role("link", name="Show results").click()
    expect(page.get_by_role("table", name="Totals")).to_contain_text("model-a")
    page.get_by_role("link", name="Resume").click()
    button("Undo last answer").click()
    expect(screen).to_contain_text("Call 1 of 2")
    button("None right (0)").click()
    expect(screen).to_contain_text("Call 2 of 2")
    button("No speech").click()
    with page.expect_download() as captured:
        page.get_by_role("link", name="Export JSON").click()
    assert json.loads(captured.value.path().read_bytes())["verdicts"] == {"none": 1, "no_speech": 1}

    visit(page, viewer, f"#/calls?id=dmr-group::{calls.GROUP}")
    settled(page)
    button("Listening test").click()
    page.get_by_role("combobox", name="Test", exact=True).select_option("sound")
    page.get_by_label("Number of calls").fill("1")
    button("Start test").click()
    heard(page, 3)
    expect(screen).not_to_contain_text("Less rumble")
    for name in ("A", "B", "C"):
        button("Play " + name).click()
        until(
            page,
            """name => document.querySelector('audio[aria-label="Sound '+name+'"]').currentTime > 0""",
            arg=name,
        )
    button("No difference (0)").click()
    expect(page.get_by_role("table", name="Totals")).to_contain_text("Less rumble")
    page.get_by_text("By mode and signal strength", exact=True).click()
    expect(page.get_by_role("table", name="By mode and strength")).to_contain_text("dmr")


def keyboard(page: Page, viewer: Viewer) -> None:
    prepare(page, viewer)

    def press(role, name):
        viewer.tab_to(page, page.get_by_role(role, name=name, exact=True))
        page.keyboard.press("Enter")

    press("button", "Listening test")
    viewer.tab_to(page, page.get_by_label("Number of calls"))
    page.keyboard.press("ControlOrMeta+a")
    page.keyboard.type("2")
    press("button", "Start test")
    heard(page)
    activate(page, viewer, help_button(page))
    viewer.tab_to(page, option(page))
    page.keyboard.press("Space")
    expect(option(page)).not_to_be_checked()
    close_help(page)
    page.evaluate(
        """window.addEventListener('keydown', event => {
            window.consumed = event.defaultPrevented;
        }, { once: true })"""
    )
    page.keyboard.press("s")
    assert page.evaluate("window.consumed") is False, "Listening consumed a disabled shortcut"
    expect(page.locator("#view")).to_contain_text("Call 1 of 2")
    activate(page, viewer, help_button(page))
    viewer.tab_to(page, option(page))
    page.keyboard.press("Space")
    expect(option(page)).to_be_checked()
    close_help(page)
    page.keyboard.press("r")
    until(page, "document.querySelector('#view audio').currentTime > 0")
    page.keyboard.press("1")
    expect(page.locator("#view")).to_contain_text("Call 2 of 2")
    page.keyboard.press("s")
    expect(page.get_by_role("table", name="Totals")).to_contain_text("model-b")
    expect(page.get_by_role("heading", name="Results", exact=False).last).to_be_focused()
    press("link", "Listening tests")
    press("link", "Choose calls in Search")
    settled(page)
    visit(page, viewer, f"#/search?id=dmr-group::{calls.GROUP}&kind=call")
    settled(page)
    press("button", "Listening test")
    viewer.tab_to(page, page.get_by_role("combobox", name="Test", exact=True))
    page.keyboard.press("t")
    page.keyboard.press("Tab")
    page.keyboard.press("ControlOrMeta+a")
    page.keyboard.type("1")
    press("button", "Start test")
    heard(page)
    box = page.get_by_role("textbox", name="What did you hear?")
    expect(box).to_be_focused()
    page.keyboard.type("bring the lantern")
    expect(box).to_have_value("bring the lantern")
    page.keyboard.press("Control+Enter")
    expect(
        page.get_by_role("table", name="Totals").get_by_role("row").filter(has_text="model-b")
    ).to_contain_text("0.0%")
