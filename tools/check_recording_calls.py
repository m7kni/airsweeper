"""Prove interval details and old bookmarks without a private database in Chromium."""

import socket
import threading
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import uvicorn
from playwright.sync_api import expect, sync_playwright

from airsweeper.config import Config
from airsweeper.web import collection, create_app
from tests.test_collection import _gallery_inputs
from tests.test_web_recording_calls import END, RECENT, SIGNAL, START, make_recording_calls


@contextmanager
def serve(folder):
    with closing(socket.socket()) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/"
        server = uvicorn.Server(uvicorn.Config(create_app(folder, Config()), log_level="warning"))
        worker = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        try:
            yield url
        finally:
            server.should_exit = True
            worker.join(timeout=5)
            assert not worker.is_alive(), "Loopback server did not stop"


def exercise(page, url):
    requests = []
    page.on("request", lambda request: requests.append(urlsplit(request.url).path))
    page.goto(url + "#/signal/1")
    main = page.get_by_role("main")
    expect(main.get_by_role("heading", name="Each time it was heard")).to_be_visible()
    signal = page.request.get(url.rstrip("/") + SIGNAL).json()
    for name, start, end, edges in (
        ("second-visit", START, END, "199.999000 to 200.001000"),
        ("first-visit", RECENT, "2000-01-02T00:00:01.361111Z", "199.998600 to 200.001400"),
    ):
        details = main.locator("details").filter(has_text=f"Recording: {name}")
        if not details.evaluate("node => node.open"):
            details.locator("summary").press("Enter")
        expect(details.get_by_text(f"{start} to {end}, {edges} MHz", exact=False)).to_be_visible()
        expect(details).to_contain_text("Find possible calls")
        expect(details).to_contain_text("candidates only")
        expect(details.get_by_role("link", name=name)).to_be_visible()
    # A tab left open across an upgrade can have a signal id in its history state.
    page.evaluate("history.pushState({calls: {signal: '1'}}, '', '#/conversations')")
    page.goto(url + "#/messages")
    expect(main).to_contain_text("Messages and data")
    expect(main).to_contain_text("Protocol reports")
    expect(main).to_contain_text("Checked and clear")
    expect(main.get_by_role("button", name="Filter")).to_have_count(0)
    expect(page).to_have_url(url + "#/messages")
    page.go_back()
    expect(main).to_contain_text("Calls in the viewer")
    expect(main.get_by_role("search")).to_have_count(0)
    main.get_by_role("link", name="Back to signal").click()
    expect(page).to_have_url(url + "#/signal/1")
    assert page.request.get(url.rstrip("/") + SIGNAL).json() == signal
    for route in ("conversations", "messages"):
        page.goto(url + "#/" + route)
        expect(main.get_by_role("heading", level=1)).to_be_focused()
        main.get_by_role("link", name="Back to Spectrum").click()
        expect(page).to_have_url(url + "#/")
    for route, heading in (
        ("unknown", "Unknown signals"),
        ("recordings", "Recordings"),
        ("types", "What airsweeper knows"),
    ):
        page.goto(url + "#/" + route)
        expect(main.get_by_role("heading", name=heading, exact=True)).to_be_visible()
    assert not any(
        p.startswith(("/api/conversations", "/api/messages")) or p.endswith(".mp3")
        for p in requests
    )


def offline_gallery(browser, root):
    config = _gallery_inputs(root)
    collection.main(["--config", str(config), "build"])
    index = root / "private/site/index.html"
    with browser.new_context(offline=True) as context:
        page = context.new_page()
        page.goto(index.as_uri())
        page.locator('a[data-level="unidentified"]').click()
        expect(page.get_by_text("generated-example", exact=True)).to_be_visible()
        expect(page.get_by_text("kept-example", exact=True)).to_be_visible()
        expect(page.locator("audio")).to_have_count(2)
        page.go_back()
        expect(page).to_have_url(index.as_uri())


def main():
    with TemporaryDirectory() as scratch, sync_playwright() as playwright:
        folder = make_recording_calls(Path(scratch))
        with playwright.chromium.launch() as browser, serve(folder) as url:
            for width in (480, 1440):
                with browser.new_context(
                    timezone_id="Pacific/Honolulu", viewport={"width": width, "height": 800}
                ) as context:
                    exercise(context.new_page(), url)
            offline_gallery(browser, Path(scratch))
    print(
        "Chromium: both intervals, UTC rollover, history, moved screens, public navigation and offline gallery passed"
    )


if __name__ == "__main__":
    main()
