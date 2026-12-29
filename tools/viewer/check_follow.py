"""Follow invented calls, share a read position and keep alerts when a follow is removed."""

from __future__ import annotations

import json
import os
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

from playwright.sync_api import Page, expect

from tests.viewer.data import Recording, calls
from tools.viewer.check_calls import begin, load
from tools.viewer.check_edits import activate
from tools.viewer.check_player import open_queue, player, press, queue, reaches, shut, tone, until
from tools.viewer.check_search import catch_up, settled, visit
from tools.viewer.run import Viewer, _watch

EDITS = True
SOUND = True


def keep_alert(page: Page, viewer: Viewer, name: str, *, keyboard_only: bool) -> None:
    press = activate(page, viewer, keyboard_only)
    press(page.get_by_role("link", name="Set up alerts"))
    press(page.get_by_role("button", name="Preview"))
    save = page.get_by_role("button", name="Save alert")
    expect(save).to_be_enabled()
    press(save)
    heading = page.get_by_role("heading", name=name, exact=True)
    expect(heading).to_be_visible()

    visit(page, viewer, "#/following")
    press(page.get_by_role("button", name="Stop following", exact=True))
    dialog = page.get_by_role("dialog", name="Stop following?")
    expect(dialog).to_be_visible()
    if not keyboard_only and (folder := os.getenv("FOLLOW_SHOTS")):
        path = Path(folder)
        path.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=path / f"stop-following-{viewer.theme}.png")
    press(dialog.get_by_role("button", name="Stop following"))
    until(
        page,
        "() => [...document.querySelectorAll('main h2')].some(h => h.textContent === 'Nothing followed yet')",
    )

    later = Recording(
        "after-follow", "EX-Receiver-1", calls.SIX + timedelta(hours=3), calls.CHANNEL
    )
    later.add("calls", "dmr", **calls.lamp(10, "after-follow", source="EX-301", file=""))
    load(viewer, later)
    catch_up(viewer)
    visit(page, viewer, "#/alerts")
    expect(heading).to_be_visible()
    expect(page.get_by_text("1 transmission", exact=True)).to_be_visible()
    press(page.get_by_role("button", name="Mark seen"))
    press(page.get_by_role("link", name="Seen (1)", exact=True))
    expect(heading).to_be_visible()
    expect(page.get_by_text("1 transmission", exact=True)).to_be_visible()


def paging(page: Page, viewer: Viewer) -> None:
    """Read past the first 50 entries and pause polling when away from the top."""
    assert viewer.audio
    load(viewer, calls.long(51))
    catch_up(viewer)
    source = viewer.audio / "ex-long-0.mp3"
    tone(source, 15)
    for i in range(1, 51):
        shutil.copy(source, viewer.audio / f"ex-long-{i}.mp3")
    browser = page.context.browser
    assert browser
    with browser.new_context(color_scheme=viewer.theme) as context:
        faults = _watch(context, viewer.url, viewer.expected)
        tab = context.new_page()
        # The 30 second polling contract applies only without a stream. A connected
        # page listens for hints and uses a slower safety timer instead.
        tab.add_init_script("delete window.EventSource")
        tab.clock.install()
        polls: list[str] = []
        tab.on("request", lambda req: polls.append(req.url) if "/arrivals?" in req.url else None)
        visit(tab, viewer, "#/calls?tab=calls&id=dmr-group::EX-TG-Long")
        settled(tab)
        tab.evaluate("scrollTo(0, document.documentElement.scrollHeight)")
        assert tab.evaluate("scrollY > 0")
        tab.clock.fast_forward(31_000)
        tab.evaluate("scrollTo(0, 0)")
        assert not polls
        with tab.expect_request(lambda req: "/arrivals?" in req.url):
            tab.clock.fast_forward(31_000)
        tab.get_by_role("button", name="Play all", exact=True).click()
        reaches(tab, 0.2)
        open_queue(tab)
        expect(queue(tab)).to_have_count(50)
        queue(tab).last.get_by_role("button", name="Play now").click()
        shut(tab)
        reaches(tab, 0.2)
        press(tab, "Next call")
        expect(player(tab)).to_contain_text("Playing 51 of 51")
        reaches(tab, 0.2)
        tab.close()

        # Check the same scroll guard with a real stream and an arrival hint.
        live = context.new_page()
        live.add_init_script("""window.EventSource = class extends EventSource {
            constructor(url) {
                super(url);
                this.addEventListener('ready', () => window.feed = this);
            }
        }""")
        visit(live, viewer, "#/calls?tab=calls&id=dmr-group::EX-TG-Long")
        settled(live)
        until(live, "window.feed?.readyState === EventSource.OPEN")
        live.evaluate("""() => {
            const real = window.fetch;
            window.arrivals = 0;
            window.fetch = (...args) => {
                if (new URL(args[0], location.href).pathname.endsWith('/arrivals')) arrivals++;
                return real(...args);
            };
        }""")
        live.evaluate("scrollTo(0, document.documentElement.scrollHeight)")
        assert live.evaluate("scrollY > 0")
        live.evaluate("feed.dispatchEvent(new Event('arrival'))")
        live.evaluate("scrollTo(0, 0)")
        assert live.evaluate("arrivals") == 0
        with live.expect_request(lambda req: "/arrivals?" in req.url):
            live.evaluate("feed.dispatchEvent(new Event('arrival'))")
        assert not faults, faults


def scan(page: Page, viewer: Viewer) -> None:
    """Scanner choices travel between screens, not into the shared read position."""
    assert viewer.audio
    for name in ("one", "two", "three", "copy"):
        tone(viewer.audio / f"ex-lamp-{name}.mp3", 8)
    visit(page, viewer, f"#/calls?id=dmr-group::{calls.GROUP}")
    settled(page)
    page.get_by_role("button", name="Play all", exact=True).click()
    reaches(page, 0.3)
    expect(page.locator(".rows").get_by_text("Played", exact=True)).to_be_visible()
    press(page, "Hold")
    expect(player(page).get_by_role("button", name="Hold")).to_have_attribute(
        "aria-pressed", "true"
    )
    if folder := os.getenv("PLAYER_SHOTS"):
        page.screenshot(path=Path(folder) / f"scan-{viewer.theme}.png")
    press(page, "Next call")
    expect(player(page)).to_contain_text("Playing 2 of 3")
    reaches(page, 0.2)
    player(page).get_by_role("combobox", name="Avoid").select_option("30")
    expect(player(page)).to_contain_text("The end of the queue.")
    press(page, "Clear the queue and close the player")


def check(page: Page, viewer: Viewer) -> None:
    keys = begin(page, viewer)
    paging(page, viewer)
    scan(page, viewer)
    page.get_by_role("button", name="Follow", exact=True).click()
    page.keyboard.insert_text("Lamp group")
    page.keyboard.press("Enter")
    expect(page.get_by_role("link", name="EX-302")).to_be_visible()
    expect(page.get_by_text("New", exact=True)).to_have_count(4)
    page.get_by_role("button", name="Queue unheard calls").click()
    open_queue(page)
    expect(queue(page)).to_have_count(3)
    assert [text.split(",")[0] for text in queue(page).locator("b").all_inner_texts()] == [
        "EX-301",
        "EX-302",
        "EX-301",
    ]
    shut(page)
    play = page.get_by_role("button", name="Play all", exact=True)
    play.click()
    expect(player(page)).to_contain_text("The end of the queue.")
    page.clock.set_fixed_time(calls.DAY + timedelta(minutes=31))
    play.click()
    reaches(page, 0.3)
    press(page, "Pause")
    expect(page.get_by_text("Played", exact=True).first).to_be_visible()
    expect(page.get_by_text("New", exact=True)).to_have_count(4)
    if folder := os.getenv("PLAYER_SHOTS"):
        page.screenshot(path=Path(folder) / f"following-{viewer.theme}.png")
    manual_playback(page, viewer, keys["ex-lamp-three.mp3"])
    browser = page.context.browser
    assert browser
    with browser.new_context(color_scheme=viewer.theme) as context:
        faults = _watch(context, viewer.url, viewer.expected)
        second = context.new_page()
        visit(second, viewer, "#/home")
        second.get_by_role("link", name="Open Following").click()
        expect(second.get_by_text("New", exact=True)).to_have_count(4)
        second.get_by_role("button", name="Mark all as seen").click()
        expect(second.get_by_text("Nothing unseen.")).to_be_visible()
        assert not faults, faults
    page.reload()
    expect(page.get_by_text("Nothing unseen.")).to_be_visible()
    late = Recording("behind", "EX-Receiver-3", calls.SIX - timedelta(hours=1), calls.CHANNEL)
    late.add("calls", "dmr", **calls.lamp(10, "behind", source="EX-303", file=""))
    load(viewer, late)
    page.get_by_role("button", name="Refresh", exact=True).click()
    expect(page.get_by_role("listitem").filter(has_text="Imported late")).to_have_count(1)
    expect(page.get_by_text("New", exact=True)).to_have_count(0)
    expect(page.get_by_role("button", name="Queue unheard calls")).to_be_disabled()
    # Finish indexing the late call so the alert saves it as a past match.
    catch_up(viewer)
    keep_alert(page, viewer, "Lamp group", keyboard_only=False)


def manual_playback(page: Page, viewer: Viewer, key: str) -> None:
    """Avoid applies to automatic choices, not to a replay or a timed phrase."""
    press(page, "Hold")
    expect(player(page).get_by_role("button", name="Hold")).to_have_attribute(
        "aria-pressed", "true"
    )
    player(page).get_by_role("combobox", name="Avoid").select_option("60")
    expect(player(page)).to_contain_text("The end of the queue.")
    press(page, "Replay Last")
    page.get_by_role("dialog").get_by_role("button", name="EX-301, 18:00:01").click()
    expect(player(page)).to_contain_text("Playing 1 of 3")
    reaches(page, 0.2)
    press(page, "Next call")
    expect(player(page)).to_contain_text("The end of the queue.")
    parts = [{"start": 4, "end": 7, "text": "to EX-Mill"}]
    viewer.pg.execute(
        "UPDATE transcript SET segments=%s WHERE event_key=%s", (json.dumps(parts), key)
    )
    page.get_by_role("link", name="18:00:01").click()
    phrase = page.locator(".talk").get_by_role("button", name="to EX-Mill")
    phrase.click()
    expect(phrase).to_have_attribute("aria-current", "true")
    reaches(page, 4)
    press(page, "Pause")
    if folder := os.getenv("PLAYER_SHOTS"):
        page.screenshot(path=Path(folder) / f"manual-{viewer.theme}.png")
    page.keyboard.press("Escape")
    expect(page.get_by_text("New", exact=True)).to_have_count(4)


def keyboard(page: Page, viewer: Viewer) -> None:
    begin(page, viewer)
    recent = Recording(
        "recent", "EX-Receiver-3", datetime.now(UTC) - timedelta(days=1), calls.CHANNEL
    )
    recent.add("calls", "dmr", **calls.lamp(10, "zero", source="EX-301"))
    load(viewer, recent)
    catch_up(viewer)
    visit(page, viewer, f"#/search?id=dmr-radio::EX-301&freq={calls.CHANNEL}")
    settled(page)
    viewer.tab_to(page, page.get_by_role("button", name="Save this search"))
    page.keyboard.press("Enter")
    page.keyboard.insert_text("Lamp radio")
    page.keyboard.press("Enter")
    expect(page.locator("#toast")).to_contain_text("Search saved")
    visit(page, viewer, "#/tags?tab=saved")
    viewer.tab_to(page, page.get_by_role("button", name="Follow saved search Lamp radio"))
    page.keyboard.press("Enter")
    page.keyboard.press("Enter")
    expect(page.get_by_text("New", exact=True)).to_have_count(3)
    viewer.tab_to(page, page.get_by_role("button", name="Queue unheard calls"))
    page.keyboard.press("Enter")
    expect(page.locator("#player")).to_contain_text("EX-301")
    expect(page.get_by_text("New", exact=True)).to_have_count(3)
    keep_alert(page, viewer, "Lamp radio", keyboard_only=True)
