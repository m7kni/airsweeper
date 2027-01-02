"""Keyboard queue recovery and live-region updates in the viewer, without playing any sound."""

from __future__ import annotations

import json
import re
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from playwright.sync_api import Page, expect

from tests.viewer.data import Recording
from tools.viewer import check_live
from tools.viewer.check_calls import load
from tools.viewer.check_player import play, until
from tools.viewer.check_recording_strip import start_recording
from tools.viewer.check_search import prepare
from tools.viewer.run import Viewer

EDITS = True
EXPORT = "00000000-0000-4000-8000-000000000001"
MISSING = "a" * 64
UNREAD = "#unread-status"
RECORDING = "#recording-status"
EXPORT_ERROR = "#exports [role=status]"
DETAIL_ERROR = "#panel-errors"
TOAST = "#toast-status"
QUEUE = "#queue-status"


@contextmanager
def viewer_settings(folder, pg):
    settings = check_live.viewer_settings(folder, pg)
    with check_live.service() as peer:
        global radio
        radio = peer
        yield settings


def go(page: Page, viewer: Viewer) -> None:
    now = datetime.now(UTC)
    page.clock.install(time=now)
    page.clock.pause_at(now + timedelta(seconds=1))
    page.goto(viewer.url + "#/home")
    expect(page.get_by_role("heading", name="Home", exact=True)).to_be_visible()


def watch(page: Page, selector: str) -> None:
    page.evaluate(
        """selector => {
        window.liveChanges ??= {};
        const node = document.querySelector(selector);
        if (!node) return;
        const updates = [];
        new MutationObserver(() => updates.push(node.textContent)).observe(node,
            { subtree: true, childList: true, characterData: true });
        window.liveChanges[selector] = { node, updates };
    }""",
        selector,
    )


def changes(page: Page, selector: str) -> list[str] | None:
    return page.evaluate(
        """selector => {
        const watched = window.liveChanges[selector];
        return watched?.node === document.querySelector(selector) ? watched.updates : null;
    }""",
        selector,
    )


def spoken(page: Page, selector: str) -> str | None:
    return page.evaluate(
        """selector => {
        const node = document.querySelector(selector);
        return node?.matches('[role=status], [role=alert]') && node.checkVisibility()
            && !node.closest('[aria-hidden=true], [inert]') ? node.textContent : null;
    }""",
        selector,
    )


def badge(page: Page, viewer: Viewer, n: int) -> None:
    with page.expect_response(viewer.url + "api/v1/alerts/count") as asked:
        page.evaluate("document.dispatchEvent(new Event('alerts-changed'))")
    assert asked.value.json() == {"unread": n}
    if n:
        expect(page.locator("#side .badge")).to_be_visible()
        expect(page.locator("#side .badge")).to_contain_text(str(n))
    else:
        expect(page.locator("#side .badge")).to_be_hidden()


def check(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    # An export restored after a reload is not downloaded automatically. Keep its worker lease
    # current so only the browser acts on the card during the error and recovery checks.
    viewer.pg.execute(
        """INSERT INTO viewer.job(id,kind,spec,state,total,lease)
        VALUES(%s,'export','{"format":"json","items":1}','running',1,now()+interval '1 hour')""",
        (EXPORT,),
    )
    # Exercise the fallback polls on the frozen clock. The synthetic radio and
    # the held export do not send server hints. check_job_hints covers the stream.
    page.add_init_script("delete window.EventSource")
    page.add_init_script(f"localStorage.setItem('airsweeper-export:{EXPORT}', '1')")
    go(page, viewer)
    toolbar = page.locator("#topq")
    toolbar.focus()
    cancel = page.get_by_role("button", name="Cancel the export of 1 item")
    expect(cancel).to_be_visible()
    problems = []

    for selector in (UNREAD, RECORDING, DETAIL_ERROR, TOAST, QUEUE):
        if spoken(page, selector) != "":
            problems.append(f"{selector} was not mounted empty before its first update")
        watch(page, selector)
    # The card is already running, so its existing status may contain that state.
    if spoken(page, EXPORT_ERROR) is None:
        problems.append("the export status was not mounted before its first error")
    watch(page, EXPORT_ERROR)

    viewer.pg.execute("""INSERT INTO viewer.follow(id,name,filters,revision,alert_on,unread)
        SELECT gen_random_uuid(),'Example alert','{}',gen_random_uuid(),true,'{"count":1}'
        FROM generate_series(1,3)""")
    badge(page, viewer, 3)
    if not page.locator("#side").get_by_role("link", name=re.compile("3 unread alerts")).count():
        problems.append("the badge did not give its count any accessible context")
    badge(page, viewer, 3)
    viewer.pg.execute("UPDATE viewer.follow SET unread=NULL")
    badge(page, viewer, 0)
    if changes(page, UNREAD) != ["3 unread alerts", "0 unread alerts"]:
        problems.append("unread announcements did not follow count changes only")
    viewer.pg.execute("UPDATE viewer.follow SET unread='{\"count\":1}'")
    badge(page, viewer, 3)

    one = start_recording(radio)
    page.clock.run_for(15_000)
    timer = page.get_by_role("timer")
    expect(timer).to_be_visible()
    before = timer.inner_text()
    if not page.get_by_role("timer", name=re.compile("Elapsed recording time.*A")).count():
        problems.append("the elapsed recording timer had no accessible name")
    if timer.get_attribute("aria-live") not in (None, "off"):
        problems.append("the elapsed recording timer was live")
    if not re.search(r"\bA\b.*\brunning\b", spoken(page, RECORDING) or "", re.IGNORECASE):
        problems.append("starting a recording was not announced")
    # Let the timer tick before the next poll can rebase it on the server's clock.
    page.clock.run_for(1_500)
    until(
        page,
        "before => document.querySelector('#strip [role=timer]').textContent !== before",
        arg=before,
    )
    # Wait for an unchanged-state reply to render before advancing to the following poll.
    strip = page.get_by_role("region", name="Live recordings")
    one["save_note"] = "Example status refreshed."
    page.clock.run_for(2_100)
    expect(strip.get_by_text("Example status refreshed.", exact=True)).to_be_visible()
    if len(changes(page, RECORDING) or []) != 1:
        problems.append("recording ticks or unchanged polls changed the announcement")
    one.update(state="saving", recorded_s=5)
    page.clock.run_for(2_100)
    expect(strip.get_by_text("Recording: saving")).to_be_visible()
    if not re.search(r"\bA\b.*\bsaving\b", spoken(page, RECORDING) or "", re.IGNORECASE):
        problems.append("saving the recording was not announced")
    expect(toolbar).to_be_focused()

    # Inject an ordinary notice through the public toast call to isolate its hover timer.
    page.evaluate("async () => (await import('/core/toast.js')).toast('Example notice.')")
    notice = page.locator("#toast").get_by_text("Example notice.", exact=True)
    expect(notice).to_be_visible()
    if spoken(page, TOAST) != "Example notice.":
        problems.append("the ordinary toast did not use a mounted live region")
    notice.hover()
    page.clock.run_for(6_000)
    if not notice.is_visible():
        problems.append("the ordinary toast expired while hovered")
    toolbar.hover()
    page.clock.run_for(6_000)
    expect(notice).to_be_hidden()
    expect(toolbar).to_be_focused()

    page.evaluate("""async () => (await import('/core/toast.js')).toast('Example action.',
        {label: 'Continue', run: () => { window.noticeContinued = true; }})""")
    page.get_by_role("button", name="Dismiss notice", exact=True).click()
    expect(page.locator("#toast")).to_be_hidden()
    assert not page.evaluate("window.noticeContinued"), "Dismissing ran the notice action"

    job = f"/api/v1/jobs/{EXPORT}/cancel"
    status = f"/api/v1/exports/{EXPORT}"
    viewer.expected.update({f"503 for {job}", f"503 for {status}"})
    viewer.pg.execute("ALTER TABLE viewer.job RENAME TO example_held_job")
    try:
        with page.expect_response(viewer.url.rstrip("/") + job) as asked:
            cancel.click()
        assert asked.value.status == 503
        expect(
            page.locator("#exports").get_by_text(re.compile("^Not cancelled\\."))
        ).to_be_visible()
        if not (spoken(page, EXPORT_ERROR) or "").startswith("Not cancelled."):
            problems.append("the export cancel error was not announced")
        if not cancel.evaluate("el => el === document.activeElement"):
            problems.append("the failed export cancellation lost keyboard focus")
        toolbar.focus()
        for elapsed in (1_100, 5_100):
            with page.expect_response(viewer.url.rstrip("/") + status) as asked:
                page.clock.run_for(elapsed)
            assert asked.value.status == 503
            expect(
                page.locator("#exports").get_by_text(re.compile("goes on without this page"))
            ).to_be_visible()
        if not (spoken(page, EXPORT_ERROR) or "").endswith("The export goes on without this page."):
            problems.append("the export poll error was not announced")
        if len(changes(page, EXPORT_ERROR) or []) != 2:
            problems.append("export errors were repeated or not written into the mounted status")
        expect(toolbar).to_be_focused()
    finally:
        viewer.pg.execute("ALTER TABLE viewer.example_held_job RENAME TO job")

    for suffix in ("", "/conversation", "/source", "/redecode"):
        viewer.expected.add(f"404 for /api/v1/items/{MISSING}{suffix}")
    missing_requests = []
    page.on("request", lambda request: missing_requests.append(urlsplit(request.url).path))
    page.evaluate("key => location.hash = `#/home?item=${key}`", MISSING)
    message = "This item is not in the search copy any more."
    expect(page.locator("#panel .problem").filter(has_text=message).first).to_be_visible()
    if f"/api/v1/items/{MISSING}/thread" in missing_requests:
        problems.append("the thread endpoint was requested for a missing item")
    detail = changes(page, DETAIL_ERROR) or []
    if len(detail) != 1 or message not in detail[0] or not spoken(page, DETAIL_ERROR):
        problems.append("the shared detail failure was not announced once")
    assert not problems, "; ".join(problems)
    page.clock.resume()  # The final accessibility audit needs working timers.


def keyboard(page: Page, viewer: Viewer) -> None:
    made = Recording("example-queue", "EX-Receiver", datetime(2025, 7, 20, tzinfo=UTC), 100_125_000)
    for second in (10, 40):
        made.add("calls", "nfm", second, seconds=6, status="audio", file="")
    load(viewer, made)
    prepare(viewer)
    prior, other = [
        (key, uid.hex)
        for key, uid in viewer.pg.execute("""SELECT e.event_key, r.uid
        FROM event e JOIN recording r ON r.id=e.recording_id WHERE e.t::date='2025-07-20'
        ORDER BY e.t""")
    ]
    saved = json.dumps([dict(zip(("key", "rec"), prior, strict=True))])
    page.add_init_script(f"""sessionStorage.setItem('airsweeper-viewer-queue', {json.dumps(saved)});
        sessionStorage.setItem('airsweeper-viewer-place', '{{"at":0,"from":2}}');""")
    audio_requests = []
    page.on(
        "request",
        lambda request: (
            audio_requests.append(request.url) if request.resource_type == "media" else None
        ),
    )
    go(page, viewer)
    player = page.get_by_role("region", name="Player")
    seek = player.get_by_role("slider", name="Place in the call")
    clear = player.get_by_role("button", name="Clear the queue and close the player")
    undo = page.get_by_role("button", name="Undo", exact=True)
    expect(seek).to_have_value("2")
    page.evaluate("""document.addEventListener('focusin', ({target, relatedTarget}) => {
        if (target.closest('#toast') && !relatedTarget?.closest('#toast')) window.beforeToast = relatedTarget;
    })""")
    viewer.tab_to(page, clear)
    page.keyboard.press("Enter")
    expect(player).to_be_hidden()
    assert not undo.evaluate("el => el === document.activeElement"), "Undo took focus on arrival"
    viewer.tab_to(page, undo)
    page.clock.run_for(11_000)
    assert undo.is_visible(), "Queue Undo disappeared after the toast timer"
    expect(undo).to_be_focused()
    assert "Undo" in (spoken(page, QUEUE) or ""), "The queue notice did not announce Undo"
    page.keyboard.press("Enter")
    expect(seek).to_have_value("2")
    assert page.evaluate("""() => window.beforeToast?.checkVisibility()
        ? document.activeElement === window.beforeToast : document.activeElement !== document.body"""), (
        "Undo did not return keyboard focus"
    )

    # The public player event replaces the queue. Its call has no sound, so the player
    # sends a later ordinary notice when it skips that call. This must not replace Undo.
    play(page, " ".join(other))
    expect(page.locator("#toast").get_by_text(re.compile("^Skipped:"))).to_be_visible()
    assert undo.is_visible(), "A later queue notice replaced Undo"
    page.clock.run_for(11_000)
    expect(page.locator("#toast").get_by_text(re.compile("^Skipped:"))).to_be_hidden()
    viewer.tab_to(page, undo)
    page.keyboard.press("Enter")
    expect(seek).to_have_value("2")
    assert json.loads(
        page.evaluate("sessionStorage.getItem('airsweeper-viewer-queue')")
    ) == json.loads(saved)

    viewer.tab_to(page, clear)
    page.keyboard.press("Enter")
    viewer.tab_to(page, undo)
    page.keyboard.press("Escape")
    expect(undo).to_be_hidden()
    assert page.evaluate("document.activeElement !== document.body"), (
        "Dismissal lost keyboard focus"
    )
    expect(player).to_be_hidden()
    # Both notices fit on a phone, even with the player and the bottom navigation open.
    page.set_viewport_size({"width": 390, "height": 844})
    page.reload()
    expect(seek).to_have_value("2")
    play(page, " ".join(other))
    expect(page.locator("#toast").get_by_text(re.compile("^Skipped:"))).to_be_in_viewport()
    viewer.tab_to(page, undo)
    expect(undo).to_be_in_viewport()
    expect(page.get_by_role("button", name="Dismiss queue notice", exact=True)).to_be_in_viewport()
    assert not audio_requests, "This check must not request audio"
    page.clock.resume()
