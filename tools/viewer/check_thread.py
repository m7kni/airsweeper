"""Message threads in the detail drawer and the Messages thread view, in headless Chromium."""

from __future__ import annotations

import re
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import Page, expect

from tests.viewer.data import messages
from tools.viewer.check_edits import activate
from tools.viewer.check_search import prepare
from tools.viewer.run import Viewer

META = {
    "pocsag": ("Function: 1", "Speed (baud): 1200"),
    "ermes": ("Paging area: EX-1", "Zone: 2"),
    "tetra": ("PDU: SDS",),
    "dmr-data": ("Payload: complete", "Blocks: 3"),
    "meshtastic": ("Hop limit: 2",),
    "meshcore": ("Hop limit: 1",),
    "aprs": ("Type: UI",),
}


def _load(viewer: Viewer) -> tuple[str, dict[str, str]]:
    with TemporaryDirectory() as folder:
        recording, keys = messages.load_threads(viewer.pg, Path(folder))
    prepare(viewer)
    return recording, keys


def _open_thread(page: Page, viewer: Viewer, recording: str, key: str) -> None:
    page.goto(f"{viewer.url}#/messages?recording={recording}&item={key}&rec={recording}")
    panel = page.get_by_role("complementary", name="Details")
    expect(panel.get_by_role("heading", name="Thread", exact=True)).to_be_visible()
    expect(panel.locator(".thread-view .thread-item")).to_have_count(3)


def _protocols(
    page: Page, viewer: Viewer, recording: str, keys: dict[str, str], keys_only: bool
) -> None:
    protocols = ["pocsag"] if keys_only else list(messages.THREAD_TEXTS)
    for protocol in protocols:
        first, second, third, other = messages.THREAD_TEXTS[protocol]
        _open_thread(page, viewer, recording, keys[second])
        panel = page.get_by_role("complementary", name="Details")
        thread = panel.locator(".thread-view")
        expect(thread.locator(".thread-text")).to_have_text([first, second, third])
        expect(thread.get_by_text(other, exact=True)).to_have_count(0)
        expect(thread.locator(".thread-item.current")).to_have_attribute("data-key", keys[second])
        expect(thread.get_by_text("This message", exact=True)).to_be_visible()
        for text in META[protocol]:
            expect(thread).to_contain_text(text)
        # The jump-to-item button opens the earlier message in the same thread.
        earlier = thread.locator(".thread-item").first
        press = activate(page, viewer, keys_only, most=300)
        press(earlier.get_by_role("button", name=re.compile("^Open message at")))
        expect(panel.locator(".thread-item.current")).to_have_attribute("data-key", keys[first])
        expect(panel.locator(".thread-view .thread-item")).to_have_count(3)


def _thread_view(
    page: Page, viewer: Viewer, recording: str, keys: dict[str, str], keys_only: bool
) -> None:
    third = keys[messages.THREAD_TEXTS["pocsag"][2]]
    viewer.pg.execute("UPDATE radio.event SET encrypted=true WHERE event_key=%s", (third,))
    page.goto(f"{viewer.url}#/messages?recording={recording}&type=pocsag")
    expect(page.get_by_role("table", name="Messages", exact=True)).to_be_visible()
    press = activate(page, viewer, keys_only, most=400)
    toggle = page.get_by_role("checkbox", name="Thread view", exact=True)
    press(toggle)
    expect(toggle).to_be_checked()
    cards = page.locator(".thread-cards .thread-card")
    expect(cards).to_have_count(2)
    one = cards.filter(has_text="3 messages")
    expect(one).to_be_visible()
    expect(one).to_contain_text("Text not shown")
    expect(one).to_contain_text("Encrypted")
    expect(one).to_contain_text("EX-T1")
    expect(one).to_contain_text("EX-S1")
    assert messages.THREAD_TEXTS["pocsag"][2] not in one.inner_text()
    expect(cards.filter(has_text="1 message")).to_contain_text("Other pager")
    press(one.get_by_role("button", name=re.compile("^Open thread with")))
    panel = page.get_by_role("complementary", name="Details")
    expect(panel.get_by_role("heading", name="Thread", exact=True)).to_be_visible()
    expect(panel.locator(".thread-item.current")).to_have_attribute("data-key", third)
    expect(panel.locator(".thread-view")).to_contain_text("Text not shown")


def check(page: Page, viewer: Viewer) -> None:
    recording, keys = _load(viewer)
    _protocols(page, viewer, recording, keys, keys_only=False)
    _thread_view(page, viewer, recording, keys, keys_only=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    recording, keys = _load(viewer)
    _protocols(page, viewer, recording, keys, keys_only=True)
    _thread_view(page, viewer, recording, keys, keys_only=True)
