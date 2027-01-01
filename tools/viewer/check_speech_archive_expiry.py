"""Recover a pinned speech drill-down after the next archive recount."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Locator, Page, expect

from airsweeper.listen import transcript_queue
from airsweeper.viewer.db import Database
from airsweeper.viewer.refresh import speech
from tests.viewer import data
from tests.viewer.data import calls
from tools.viewer.check_calls import keys, load
from tools.viewer.check_search import count, prepare, settled, shown, visit
from tools.viewer.run import Viewer

_BASE = "/api/v1/calls/conversations"
_MODEL = "atc-whisper"


def _recount(viewer: Viewer) -> None:
    async def run() -> None:
        db = Database(viewer.pg.info.dsn, viewer.pg.info.dsn)
        await db.open()
        try:
            await speech.rebuild(db)
        finally:
            await db.close()

    with ThreadPoolExecutor(1) as other:  # Playwright runs its event loop on this thread.
        other.submit(lambda: asyncio.run(run())).result(timeout=40)


def _exercise(page: Page, viewer: Viewer, *, keyboard_only: bool) -> None:
    made = data.Recording("speech-expiry", "EX-Receiver-1", calls.DAY, 125_000_000)
    for index in range(2):
        made.add(
            "calls",
            "airband-am",
            10 + 30 * index,
            seconds=4,
            status="audio",
            file=f"ex-air-{index}.mp3",
        )
    load(viewer, made)
    refs = keys(viewer)
    transcript_queue.register(viewer.pg, "invented")
    prepare(viewer)
    _recount(viewer)

    def press(control: Locator) -> None:
        if keyboard_only:
            if not control.evaluate("node => node === document.activeElement"):
                viewer.tab_to(page, control, most=650)
            page.keyboard.press("Enter")
        else:
            control.click()

    def waiting(n: int) -> Locator:
        return page.get_by_role("region", name="Speech transcription").get_by_role(
            "link", name=f"{_MODEL}: {n} waiting"
        )

    def generation(control: Locator) -> str:
        address = control.get_attribute("href")
        assert address
        return json.loads(parse_qs(urlsplit(address.removeprefix("#")).query)["speech"][0])[
            "generation"
        ]

    visit(page, viewer, "#/coverage")
    initial = waiting(2)
    expect(initial).to_be_visible()
    pinned = generation(initial)
    press(initial)
    settled(page)
    expect(count(page)).to_have_text("2 calls")
    assert shown(page) == [refs["ex-air-1.mp3"], refs["ex-air-0.mp3"]]

    # Retire the newest waiting call, then replace the actual worker snapshot.
    viewer.pg.execute(
        """INSERT INTO radio.transcript(event_key,model,version,state,attempts,priority,
            settings,run_started,source,digest) VALUES(%s,%s,'invented','no speech',1,1,
            '{}',now(),'openvino','invented-no-speech')""",
        (refs["ex-air-1.mp3"], _MODEL),
    )
    _recount(viewer)
    viewer.expected.add(f"410 for {_BASE}")
    # Reopen the saved address. It still pins the generation that was on the page.
    with page.expect_response(lambda reply: urlsplit(reply.url).path == _BASE) as expired:
        page.reload()
    assert expired.value.status == 410 and expired.value.json()["error"]["code"] == "list_expired"
    assert (
        json.loads(parse_qs(urlsplit(expired.value.url).query)["speech"][0])["generation"] == pinned
    )
    results = page.get_by_role("region", name="Results")
    recovery = results.get_by_role("link", name="Open current speech totals")
    expect(
        recovery, "Expired archive drill-down offers no link to current speech totals"
    ).to_be_visible()
    assert shown(page) == []
    expect(results.get_by_role("button", name="Load the list again")).to_have_count(0)
    press(recovery)
    latest = waiting(1)
    expect(latest).to_be_visible()
    assert generation(latest) != pinned
    press(latest)
    settled(page)
    expect(count(page)).to_have_text("1 call")
    assert shown(page) == [refs["ex-air-0.mp3"]]


def check(page: Page, viewer: Viewer) -> None:
    _exercise(page, viewer, keyboard_only=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    _exercise(page, viewer, keyboard_only=True)
