"""Everyday tasks against one invented search copy, without a radio service or file share."""

from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from tempfile import mkdtemp

import psycopg
from playwright.sync_api import Locator, Page, expect

from tests.viewer import data
from tests.viewer.data import calls
from tools.viewer import check_calls, check_edits, check_export, check_identity, check_player
from tools.viewer.check_search import box as search_box
from tools.viewer.check_search import count, of, prepare, rows, settled, shown, stored
from tools.viewer.run import Viewer

EDITS = True
Press = Callable[[Locator], None]
GROUP = "EX-TG-Week"


def week() -> list[data.Recording]:
    """One call every lunchtime, including one just outside the week."""
    days = []
    for ago in range(1, 9):
        noon = calls.DAY.replace(hour=12) - timedelta(days=ago)
        rec = data.Recording(f"day-{ago}", "EX-Receiver-1", noon, calls.CHANNEL)
        rec.add(
            "calls", "dmr", 10, source="EX-401", talkgroup=GROUP, group=True, seconds=4, status="ok"
        )
        days.append(rec)
    return days


def viewer_settings(folder: Path, pg: psycopg.Connection) -> str:
    """Prepare the copy before the worker starts. Only the conversation has local files."""
    fixture = Viewer("", "light", pg)
    check_calls.load(fixture, *week(), *calls.recordings())
    calls.transcripts(pg, check_calls.keys(fixture))
    prepare(fixture)
    audio = Path(mkdtemp(dir=folder))
    for i, name in enumerate(("one", "two", "copy", "three")):
        check_player.tone(audio / f"ex-lamp-{name}.mp3", 1, pitch=300 + i * 60)
    return f"[viewer.roots.audio]\nprefix = '{data.AUDIO}'\nfolder = '{audio}'\n"


def search(page: Page, press: Press, words: str, *, in_calls: bool = False) -> None:
    if not in_calls:
        press(page.get_by_role("link", name="Search", exact=True).first)
        expect(page.get_by_role("heading", name="Search", level=1)).to_be_visible()
        settled(page)
    box = (
        page.get_by_role("combobox", name="Search the calls", exact=True)
        if in_calls
        else search_box(page)
    )
    press(box)
    expect(box).to_be_focused()
    page.keyboard.type(words)
    press(page.get_by_role("main").get_by_role("button", name="Search", exact=True))


def conversation(page: Page, viewer: Viewer, press: Press, keys: dict[str, str]) -> None:
    switch = page.get_by_role("group", name="What to list")
    press(switch.get_by_role("button", name="Calls", exact=True))
    expect(count(page)).to_contain_text("items")
    press(page.get_by_role("button", name="Yesterday evening"))
    expect(page.locator(".active")).to_contain_text("From")
    settled(page)
    check_calls.evening(page, viewer, keys)
    search(page, press, "lantern", in_calls=True)
    expect(count(page)).to_have_text("1 item")
    check_player.watch(page)  # listen for actual audio playing, not just queue changes
    # A browser can report a sink error and still fire both playing and ended.
    page.locator("#player audio").evaluate("""audio => {
        window.playbackErrors = [];
        audio.addEventListener('error', () => {
            window.playbackErrors.push([audio.error?.code, audio.error?.message]);
        });
    }""")
    press(page.get_by_role("button", name="Play conversation:"))
    check_calls.is_whole(page, keys)
    check_calls.has_edge(page, keys)
    check_player.says(page, "The end of the queue.")
    assert not (errors := page.evaluate("window.playbackErrors")), errors
    assert check_player.starts(page) == [
        keys[f"ex-lamp-{part}.mp3"] for part in ("one", "two", "three")
    ]


def identity(page: Page, viewer: Viewer, press: Press) -> None:
    search(page, press, check_identity.RADIO)
    press(page.get_by_role("link", name="All activity of EX-101 on DMR radio"))
    expect(check_identity.total(page)).to_have_text(check_identity.SUM)
    press(page.get_by_role("button", name="Show them", exact=True))
    expect(count(page)).to_have_text("34 items")
    assert shown(page) == stored(viewer, of("EX-101", "dmr-radio"))


def group(page: Page, viewer: Viewer, press: Press) -> None:
    search(page, press, f"dmr-group::{GROUP}")
    expect(count(page)).to_have_text("8 items")
    press(page.get_by_role("button", name="Last 7 days"))
    expect(count(page)).to_have_text("7 items")
    press(page.get_by_role("link", name=f"All activity of {GROUP} on DMR talkgroup"))
    expect(check_identity.total(page)).to_contain_text(
        "7 items: 7 ordinary and 0 routine in the chosen time"
    )
    settled(page)
    assert shown(page) == stored(
        viewer, f"{of(GROUP, 'dmr-group')} AND e.t>=%s", calls.DAY - timedelta(days=7)
    )


def positions(page: Page, press: Press) -> None:
    search(page, press, "callsign::EX-120")
    press(page.get_by_role("button", name="Show the routine frames"))
    expect(count(page)).to_have_text("12 items")
    original = shown(page)
    press(page.get_by_role("button", name="Map", exact=True))
    expect(page.get_by_role("button", name="Open point:")).to_have_count(12)
    press(page.get_by_role("link", name="List", exact=True))
    table = page.get_by_role("table", name="Position reports")
    expect(table.locator("tbody tr")).to_have_count(12)
    press(page.get_by_role("link", name="Open in Search"))
    press(page.get_by_role("button", name="Export 12 matches"))
    expect(page.get_by_label("Format")).to_have_value("csv")
    with page.expect_download(timeout=20_000) as waiting:
        press(page.get_by_role("dialog").get_by_role("button", name="Export", exact=True))
    track = check_export.read(waiting.value)
    assert sorted(row["key"] for row in track) == sorted(original)
    assert {row["position.sender.value"] for row in track} == {"EX-120"}
    assert sorted(
        (float(row["position.latitude"]), float(row["position.longitude"])) for row in track
    ) == [(i / 100, -i / 100) for i in range(12)]
    press(check_export.card(page).get_by_role("button", name="Dismiss"))


def undo(page: Page, viewer: Viewer, press: Press) -> None:
    search(page, press, "type:pocsag check:failed")
    expect(rows(page)).to_have_count(15)
    targets = set(shown(page))
    press(page.get_by_role("button", name="Tag 15 items"))
    dialog = page.get_by_role("dialog", name="Tag 15 items")
    expect(dialog.get_by_role("textbox", name="Tag")).to_be_focused()
    page.keyboard.type(check_edits.TAG)
    press(dialog.get_by_role("button", name="Add tag"))
    expect(page.locator("#toast")).to_contain_text("15 of 15 changed")
    assert {key for key, _ in check_edits.tags_now(viewer)} == targets
    press(page.get_by_role("link", name="Tags and rules", exact=True).first)
    press(page.get_by_role("link", name="History", exact=True))
    press(page.get_by_role("button", name=f"Undo: Tag: {check_edits.TAG}"))
    expect(page.get_by_role("button", name=f"Redo: Tag: {check_edits.TAG}")).to_be_visible()
    assert not check_edits.tags_now(viewer)


def recordings(page: Page, press: Press, keys: dict[str, str]) -> None:
    press(page.get_by_role("link", name="Home", exact=True).first)
    expect(page.get_by_role("heading", name="Last night", exact=True)).to_be_visible()
    expect(page.get_by_role("listitem").filter(has_text="Live radio")).to_contain_text("Not set up")
    press(page.get_by_role("link", name="3 recordings", exact=True))
    table = page.get_by_role("table", name="Recordings", exact=True)
    expect(table.locator("tbody tr")).to_have_count(3)
    [night] = [recording for recording in calls.recordings() if recording.name == "night"]
    details = table.locator(f'a[href="#/recordings?recording={night.source["uid"][:32]}"]')
    press(table.get_by_role("link", name="23:30:00").and_(details))
    expect(page.get_by_text("2 of 2 audio files are missing.")).to_be_visible()
    press(page.get_by_role("link", name="See its items"))
    expect(count(page)).to_have_text("2 items")
    assert shown(page) == [keys["ex-night-early.mp3"], keys["ex-night-late.mp3"]]


def journeys(page: Page, viewer: Viewer, keyboard_only: bool) -> None:
    keys = check_calls.keys(viewer)
    page.clock.set_fixed_time(calls.DAY)
    page.goto(viewer.url + "#/calls")
    settled(page)

    def press(target: Locator) -> None:
        if not keyboard_only:
            target.click()
            return
        target.wait_for()
        if target.get_attribute("type") == "search":
            page.keyboard.press("/")
            return
        # Go back to earlier controls without relying on Tab wrapping around
        # from the browser chrome. Only keystrokes move the focus.
        earlier = target.evaluate("""node => Boolean(document.activeElement
            .compareDocumentPosition(node) & Node.DOCUMENT_POSITION_PRECEDING)""")
        for _ in range(400):
            if target.evaluate("node => node === document.activeElement"):
                page.keyboard.press("Enter")
                return
            page.keyboard.press("Shift+Tab" if earlier else "Tab")
        raise AssertionError(f"Keyboard does not reach {target}")

    conversation(page, viewer, press, keys)
    identity(page, viewer, press)
    group(page, viewer, press)
    positions(page, press)
    undo(page, viewer, press)
    recordings(page, press, keys)


def check(page: Page, viewer: Viewer) -> None:
    journeys(page, viewer, False)


def keyboard(page: Page, viewer: Viewer) -> None:
    journeys(page, viewer, True)
