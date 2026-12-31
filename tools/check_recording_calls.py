"""Prove recording-to-conversation navigation in headless Chromium on loopback."""

import socket
import sqlite3
import threading
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import uvicorn
from playwright.sync_api import expect, sync_playwright

from airsweeper.config import Config, Web
from airsweeper.web import create_app
from tests.test_web_recording_calls import (
    BOUNDS,
    END,
    LAST,
    RECENT,
    SEARCH,
    SIGNAL,
    START,
    STORE,
    make_recording_calls,
)

ACTION = "Find calls in this recording interval"


@contextmanager
def serve(folder, web):
    with closing(socket.socket()) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/"
        server = uvicorn.Server(
            uvicorn.Config(create_app(folder, Config(web=web)), log_level="warning")
        )
        worker = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        try:
            yield url
        finally:
            server.should_exit = True
            worker.join(timeout=5)
            assert not worker.is_alive(), "Loopback server did not stop"


def query(page, action, expected):
    with page.expect_response(lambda r: urlsplit(r.url).path == SEARCH) as received:
        action()
    response = received.value
    assert response.ok, response.text()
    assert parse_qs(urlsplit(response.url).query) == {k: [v] for k, v in expected.items()}
    return response.json()


def visit(page, name):
    details = page.locator("main details").filter(has_text=f"Recording: {name}")
    if not details.evaluate("node => node.open"):
        details.locator("summary").click()
    return details.get_by_role("button", name=ACTION)


def exercise(page, url, snapshot):
    requests = []
    page.on("request", lambda request: requests.append(urlsplit(request.url).path))
    page.add_init_script(
        "window.playCalls = 0; HTMLMediaElement.prototype.play = () => { window.playCalls++; return Promise.resolve(); };"
    )
    page.goto(url + "#/conversations")
    search = page.get_by_role("button", name="Search", exact=True)
    page.get_by_role("button", name="More filters").click()
    page.get_by_label("Type", exact=True).fill("dmr")
    query(page, search.click, {"type": "dmr"})
    expect(page.get_by_text("No conversations match these filters.")).to_be_visible()
    page.evaluate("location.hash = '#/signal/1'")
    expect(page.get_by_role("heading", name="Each time it was heard")).to_be_visible()
    assert requests.count(SEARCH) == 2, "The signal page fetched private calls"

    response = query(page, visit(page, "second-visit").click, BOUNDS)
    assert response["items"][0]["parts"][0]["utc"] == LAST and response["more"]
    expect(page.get_by_role("heading", name="Conversations")).to_be_focused()
    expect(
        page.get_by_text("Time and frequency matches are candidates only.", exact=False)
    ).to_be_visible()
    expect(page).to_have_url(url + "#/conversations")
    for name, value in {
        "from": START,
        "to": END,
        "low": "199.999000",
        "high": "200.001000",
    }.items():
        field = page.locator(f"[name={name}]")
        expect(field).to_be_visible()
        expect(field).to_have_value(value)
    expect(page.get_by_label("Type", exact=True)).to_have_value("")

    # A revision with the same recording count must not replace the selected player.
    selected = page.locator(".call-row").nth(1)
    selected.click()
    expect(selected).to_have_attribute("aria-current", "true")
    audio = page.locator("audio")
    expect(audio).to_be_visible()
    audio.evaluate("node => { window.chosenAudio = node; }")
    page.get_by_label("Type", exact=True).fill("dmr")
    with closing(sqlite3.connect(snapshot)) as db, db:
        db.execute("UPDATE shared_publication SET revision='fixture-two'")
    refresh = page.get_by_role("button", name="Refresh results")
    expect(refresh).to_be_visible(timeout=6500)
    assert audio.evaluate("node => node === window.chosenAudio && node.paused")
    expect(selected).to_have_attribute("aria-current", "true")
    query(page, refresh.click, BOUNDS)
    expect(refresh).to_be_hidden()
    expect(page.get_by_label("Type", exact=True)).to_have_value("dmr")

    # Pagination uses the applied filters, not the unapplied edit.
    older = page.get_by_role("button", name="Older")
    response = query(page, older.click, {**BOUNDS, "offset": "12"})
    assert [(p["utc"], p["hz"]) for item in response["items"] for p in item["parts"]] == [
        (START, 199_999_000)
    ]
    expect(page.locator(".call-row")).to_have_count(1)
    page.go_back()
    expect(visit(page, "second-visit")).to_be_visible()
    query(page, page.go_back, {"type": "dmr"})
    expect(page.get_by_label("Type", exact=True)).to_have_value("dmr")
    expect(page.get_by_role("link", name="Back to signal")).to_have_count(0)
    page.go_forward()
    expect(visit(page, "second-visit")).to_be_visible()
    query(page, page.go_forward, {**BOUNDS, "offset": "12"})
    expect(page.locator(".call-row")).to_have_count(1)
    expect(page.get_by_label("Type", exact=True)).to_have_value("")

    page.get_by_label("Type", exact=True).fill("dmr")
    query(page, search.click, {**BOUNDS, "type": "dmr"})
    expect(page.get_by_text("No conversations match these filters.")).to_be_visible()
    expect(audio).to_have_count(0)
    page.get_by_role("link", name="Back to signal").click()
    first = {
        "from": RECENT,
        "to": "2000-01-02T00:00:01.361111Z",
        "low": "199998600",
        "high": "200001400",
    }
    response = query(page, visit(page, "first-visit").click, first)
    assert [p["utc"] for item in response["items"] for p in item["parts"]] == [RECENT]
    assert page.evaluate("window.playCalls") == 0
    assert not any(path.endswith(".mp3") for path in requests), "A search fetched audio"


def keyboard(page, url):
    page.goto(url + "#/conversations")
    rows = page.locator(".call-row")
    expect(rows).to_have_count(12)
    words = page.get_by_role("searchbox")
    include = page.get_by_role("checkbox")

    def reload_from(control, expected, key="Enter", text=""):
        # Wait for a new result even when both pages have the same number of rows.
        previous = page.locator(".call-list").locator("button").first.element_handle()
        for _ in range(50):
            if control.evaluate("node => node === document.activeElement"):
                break
            page.keyboard.press("Tab")
        expect(control).to_be_focused()
        if text:
            page.keyboard.type(text)
        page.keyboard.press(key)
        previous.wait_for_element_state("hidden")
        expect(expected).to_be_focused()

    def button(name):
        return page.get_by_role("button", name=name, exact=True)

    reload_from(include, include, "Space")
    expect(include).to_be_checked()
    reload_from(words, words, text="fixture")
    reload_from(button("Search"), button("Search"))
    reload_from(button("Clear"), button("Clear"))
    expect(words).to_have_value("")
    expect(include).not_to_be_checked()
    reload_from(button("Older"), rows.first)
    expect(button("Newer")).to_be_visible()
    reload_from(button("Newer"), rows.first)
    expect(button("Newer")).to_have_count(0)
    reload_from(words, words, text="no such fixture")
    reload_from(button("Clear filters"), rows.first)
    print("Keyboard focus survived filtering, clearing, short calls and both directions of paging")


def main():
    with TemporaryDirectory() as scratch, sync_playwright() as playwright:
        folder = make_recording_calls(Path(scratch))
        with playwright.chromium.launch() as browser:
            with browser.new_context(
                timezone_id="Pacific/Honolulu", viewport={"width": 480, "height": 800}
            ) as context:
                page = context.new_page()
                with serve(folder, Web(conversation_database=STORE)) as url:
                    with browser.new_page(viewport={"width": 1440, "height": 900}) as desktop:
                        keyboard(desktop, url)
                    exercise(page, url, folder.root / STORE)
                    signal = page.request.get(url.rstrip("/") + SIGNAL).json()
            with (
                patch.dict("os.environ", AIRSWEEPER_MESSAGES="", AIRSWEEPER_PICTURES=""),
                browser.new_context() as context,
                serve(folder, Web()) as url,
            ):
                page = context.new_page()
                page.goto(url + "#/signal/1")
                assert page.request.get(url.rstrip("/") + SIGNAL).json() == signal
                expect(page.get_by_role("heading", name="Each time it was heard")).to_be_visible()
                expect(visit(page, "second-visit")).to_have_count(0)
                page.get_by_role("link", name="Conversations", exact=True).click()
                expect(
                    page.get_by_role("heading", name="Conversations are not set up")
                ).to_be_visible()
                expect(page.get_by_role("search")).to_have_count(0)
                main = page.get_by_role("main")
                expect(main).to_contain_text("Calls in the viewer")
                page.goto(url + "#/messages")
                expect(main).to_contain_text("Messages and data")
                expect(main).to_contain_text("Protocol reports")
                expect(main.get_by_role("button", name="Filter")).to_have_count(0)
                expect(page).to_have_url(url + "#/messages")
                main.get_by_role("link", name="Back to Spectrum").click()
                expect(page).to_have_url(url + "#/")
                for route, heading in (
                    ("unknown", "Unknown signals"),
                    ("recordings", "Recordings"),
                    ("types", "What airsweeper knows"),
                ):
                    page.goto(url + "#/" + route)
                    expect(main.get_by_role("heading", name=heading, exact=True)).to_be_visible()
    print(
        "API and Chromium: both visit bounds, UTC rollover, history, feed revision, empty and disabled views, unchanged signal JSON and no audio passed"
    )


if __name__ == "__main__":
    main()
