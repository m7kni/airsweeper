"""Recover the global recording strip without interrupting live streams."""

from contextlib import suppress
from datetime import UTC, datetime
from threading import Event

from playwright.sync_api import Page, expect

from tools.viewer import check_live
from tools.viewer.check_player import until
from tools.viewer.run import Viewer

# Keep exercising the default SSE and WAV paths. The Live check opts in to sockets.
viewer_settings = check_live.legacy_settings
TIMER = "document.querySelector('#strip [role=timer]')"
AUDIO = "document.querySelector('#view audio')"


def start_recording(peer: check_live.Radios) -> dict:
    now = datetime.now(UTC).isoformat()
    peer.a.update(hz=100125000, mode="nfm", state="recording", recording=check_live.PASS)
    recording = peer.a | {"id": check_live.PASS, "state": "running", "began": now, "parts": []}
    peer.recordings.append(recording)
    return recording


def check(page: Page, viewer: Viewer) -> None:
    with check_live.service() as peer:
        peer.off = True
        with page.expect_response(viewer.url + "api/v1/live") as first:
            page.goto(viewer.url + "#/home")
        assert first.value.json()["available"] is False
        expect(page.get_by_role("heading", name="Home", exact=True)).to_be_visible()
        start_recording(peer)
        peer.off = False
        # No click or visit to Live: the strip itself must find this new recording.
        until(page, f"Boolean({TIMER})", timeout=30)
        expect(page.get_by_role("button", name="Stop A", exact=True)).to_be_enabled()
        assert page.url.endswith("#/home")

        # A recording starts in another tab while the initial idle reply is in flight.
        peer.recordings.clear()
        peer.a.update(hz=None, mode=None, state="free", recording=None)
        page.add_init_script("""window.EventSource = class extends EventTarget {
            constructor() { super(); window.feed = this; }
        };
        const realFetch = window.fetch;
        window.statusReads = 0;
        window.fetch = async (...args) => {
            if (args[0] !== '/api/v1/live' || ++statusReads !== 1) return realFetch(...args);
            const reply = await realFetch(...args);
            const idle = await reply.clone().json();
            if (!idle.available || idle.recordings.length) throw new Error("expected idle service");
            await new Promise(resolve => { window.releaseStatus = resolve; });
            return reply;
        };""")
        page.reload()
        until(page, "!!window.releaseStatus && !!window.feed")
        start_recording(peer)
        page.evaluate("""() => {
            feed.dispatchEvent(new Event('ready'));
            feed.dispatchEvent(new Event('recording'));
            feed.dispatchEvent(new Event('recording'));
        }""")
        assert page.evaluate("statusReads") == 1
        page.evaluate("releaseStatus()")
        until(page, f"Boolean({TIMER})", timeout=4)
        assert page.evaluate("statusReads") == 2


def keyboard(page: Page, viewer: Viewer) -> None:
    slow, release, missing = Event(), Event(), Event()
    detail = f"/api/v1/live/recordings/{check_live.PASS}"

    class Handler(check_live.Handler):
        def do_GET(self) -> None:
            if self.path == "/v1/status" and slow.is_set():
                slow.clear()
                release.wait(15)
            if self.path == f"/v1/recordings/{check_live.PASS}" and missing.is_set():
                self.reply({"error": {"code": "not_found", "message": "No recording."}}, 404)
                return
            with suppress(ConnectionError):
                super().do_GET()

    with check_live.service() as peer:
        peer.RequestHandlerClass = Handler
        recording = start_recording(peer)
        stream = viewer.url + "api/v1/live/radios/A/"
        opened = []
        page.on(
            "request", lambda req: opened.append(req.url) if req.url.startswith(stream) else None
        )
        page.goto(viewer.url + "#/live")
        listen = page.get_by_role("button", name="Listen", exact=True)
        expect(listen).to_be_enabled()
        viewer.tab_to(page, listen)
        page.keyboard.press("Enter")
        spectrum = page.locator("#view canvas")
        expect(spectrum).to_be_visible()
        until(page, f"{AUDIO}.currentTime > 0")
        until(page, f"Boolean({TIMER})")

        try:
            with page.expect_event(
                "requestfailed", lambda req: req.url == viewer.url + "api/v1/live", timeout=12_000
            ):
                slow.set()
            assert not slow.is_set(), "the deliberately slow poll did not arrive"
            until(page, f"!{TIMER}")  # the strip must not offer stale recording controls
            assert spectrum.is_visible(), "Status timeout closed the live spectrum"
            audio_time = page.evaluate(f"{AUDIO}.currentTime")
            until(page, f"{AUDIO}.currentTime > {audio_time}")
        finally:
            release.set()
        until(page, f"Boolean({TIMER})")
        assert sorted(opened) == [stream + "events", stream + "sound"], "A stream was reopened"

        # A missing detail must not suppress a fresh radio status or stop either stream.
        viewer.expected.add(f"404 for {detail}")
        with page.expect_response(lambda res: res.url.endswith(detail) and res.status == 404):
            missing.set()
            peer.recordings.clear()
            peer.a.update(hz=100250000)
        expect(page.get_by_label("Frequency (MHz)")).to_have_value("100.25")
        assert spectrum.is_visible(), "Missing recording detail closed the spectrum"
        peer.recordings.append(recording)
        until(page, f"Boolean({TIMER})")
        assert sorted(opened) == [stream + "events", stream + "sound"], "A stream was reopened"
        check_live._shot(page, viewer, "legacy-resumed")
