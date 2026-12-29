"""Create a rule, preview it and manage a new summary in the real viewer."""

from contextlib import contextmanager
from socket import socket

from playwright.sync_api import Page, expect

from tools.viewer.check_edits import activate
from tools.viewer.check_player import until
from tools.viewer.check_search import arrive, catch_up, prepare, settled, visit
from tools.viewer.run import Viewer
from tools.viewer.smoke import Requests

EDITS = True


@contextmanager
def viewer_settings(folder, pg):
    # Reserve an unused loopback port. The browser queues, only the worker sends.
    with socket() as sock:
        sock.bind(("127.0.0.1", 0))
        yield f"alert_webhook='http://127.0.0.1:{sock.getsockname()[1]}/digest'\n"


def exercise(page: Page, viewer: Viewer, *, keys: bool) -> None:
    prepare(viewer)
    press = activate(page, viewer, keys)

    def button(name: str):
        return page.get_by_role("button", name=name, exact=True)

    def link(name: str):
        return page.get_by_role("link", name=name, exact=True)

    arrive(viewer, "old", "blue thimble", "green thimble", "blue kettle")
    catch_up(viewer)
    visit(page, viewer, "#/search?q=text%3Athimble&kind=message")
    settled(page)
    press(link("Create alert"))
    name = page.get_by_role("textbox", name="Alert name")
    name.wait_for()
    if keys:
        viewer.tab_to(page, name)
        page.keyboard.type("Thimbles")
    else:
        name.fill("Thimbles")
    save = button("Save alert")
    expect(save).to_be_disabled()
    press(button("Preview"))
    expect(page.get_by_role("heading", name="Past matches · 2 transmissions")).to_be_visible()
    press(button("Remove Messages"))
    expect(page.get_by_label("Search conditions")).to_be_focused()
    expect(save).to_be_disabled()
    press(button("Preview"))
    expect(save).to_be_enabled()
    press(save)
    expect(page.get_by_role("heading", name="Thimbles")).to_be_visible()
    press(link("Unread (0)"))
    arrive(viewer, "next", "one thimble", "a kettle", "another thimble")
    catch_up(viewer)
    press(button("Refresh"))
    expect(page.get_by_text("2 transmissions", exact=True)).to_be_visible()
    expect(page.get_by_role("listitem")).to_have_count(2)
    expect(button("Refresh")).to_be_focused()
    if not keys:
        page.get_by_role("listitem").first.get_by_role("link").click()
        expect(page.locator("#panel")).to_be_visible()
        press(link("Create alert from item"))
        expect(page.get_by_role("combobox", name="Match this item by")).to_be_visible()
        press(button("Preview"))
        expect(save).to_be_enabled()
        press(link("Cancel"))
    press(button("Mark seen"))
    press(link("Seen (1)"))
    expect(page.get_by_text("2 transmissions", exact=True)).to_be_visible()
    press(button("Turn off"))
    press(link("Off (1)"))
    expect(link("Turn on")).to_be_visible()
    press(link("Turn on"))
    press(button("Preview"))
    expect(page.get_by_role("heading", name="Past matches · 4 transmissions")).to_be_visible()
    press(save)
    press(link("Unread (0)"))
    expect(page.get_by_role("heading", name="No unread alerts")).to_be_visible()
    press(link("Seen (1)"))
    expect(page.get_by_text("2 transmissions", exact=True)).to_be_visible()
    press(button("Test delivery"))
    until(page, "document.body.innerText.includes('1 queued')")
    assert page.evaluate("document.body.scrollWidth <= innerWidth")


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=False)
    reconnect(page, viewer)


def reconnect(page: Page, viewer: Viewer) -> None:
    """Hold real replies across a lost stream. No further hint follows the new ready frame."""
    page.add_init_script("""window.feeds = [];
        window.EventSource = class extends EventSource {
          constructor(url) {
            super(url);
            feeds.push(this);
            this.addEventListener('ready', () => this.started = true);
          }
        };""")
    visit(page, viewer, "#/search?q=text%3Athimble&kind=message")
    until(
        page,
        "feeds[0]?.started && document.querySelector('#view .count')?.dataset.state === 'exact'",
    )
    page.evaluate("""() => {
        const real = window.fetch;
        const gate = new Promise(resolve => window.release = resolve);
        window.reads = {badge: 0, arrivals: 0};
        window.held = 0;
        window.fetch = async (...args) => {
          const path = new URL(args[0], location.href).pathname;
          const kind = path.endsWith('/alerts/count') ? 'badge' : path.endsWith('/arrivals') ? 'arrivals' : null;
          if (!kind || ++reads[kind] > 1) return real(...args);
          const reply = await real(...args);
          await reply.clone().json();
          held++;
          await gate;
          return reply;
        };
        document.dispatchEvent(new Event('visibilitychange'));
    }""")
    until(page, "held === 2")
    page.evaluate("feeds[0].close()")
    arrive(viewer, "missed", "another blue thimble")
    catch_up(viewer)
    page.evaluate("""async () => {
        const {nextChange, version} = await import('./core/events.js');
        const before = version('job');
        window.jobChanged = () => version('job') !== before;
        feeds[0].dispatchEvent(new Event('error'));
        feeds[0].dispatchEvent(new Event('error'));
        nextChange('job', new AbortController().signal, 100).then(() => window.polled = true);
    }""")
    until(page, "window.polled && !jobChanged()", timeout=2)
    until(page, "feeds[1]?.started", timeout=8)
    assert page.evaluate("jobChanged()")
    assert page.evaluate("reads") == {"badge": 1, "arrivals": 1}
    page.evaluate("release()")
    until(
        page, "document.querySelector('#side .badge [aria-hidden]')?.innerText === '1'", timeout=4
    )
    expect(page.locator("#side .badge .sr")).to_have_text("1 unread alert")
    until(page, "document.querySelector('#view [data-name=\"load again\"]') !== null", timeout=4)
    assert page.evaluate("feeds.length === 2 && feeds[1].readyState === EventSource.OPEN")
    # viewer-smoke uses Chromium, which reports navigation as a request failure.
    browser = page.context.browser
    if browser and browser.browser_type.name == "chromium":
        with page.expect_event("requestfailed", lambda req: req.resource_type == "eventsource"):
            page.goto("about:blank")
        faults: list[str] = []
        requests = Requests(page, viewer, faults)
        requests.open("#/alerts")
        until(page, "feeds[0]?.started")
        # The stream can be ready before the badge and inbox. As in smoke,
        # let the other requests finish before navigating away.
        page.wait_for_load_state("networkidle", timeout=15000)
        with page.expect_event("requestfailed", lambda req: req.resource_type == "eventsource"):
            requests.open("#/analysis")
        until(page, "feeds[0]?.started")
        assert not faults, f"navigation reported a failed progress stream: {faults}"
        with page.expect_event("requestfailed", lambda req: req.resource_type == "eventsource"):
            page.evaluate("feeds[0].close()")
        assert faults == [f"Failed request: {viewer.url}api/v1/events"]


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=True)
