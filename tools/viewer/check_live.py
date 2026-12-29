"""Drive the real viewer and player against a pair of invented radios on loopback."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Generator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from typing import Any, Literal

import psycopg
from playwright.sync_api import Page, expect

from airsweeper.live.app import _wav
from tests.viewer.data import calls
from tools.viewer.check_calls import keys, load
from tools.viewer.check_player import play, reaches, tone, until, where
from tools.viewer.check_search import prepare, settled
from tools.viewer.run import Viewer

SOUND = True
PASS = "EX-live-A"


class Radios(ThreadingHTTPServer):
    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.closed = Event()
        self.off = False
        self.close_status = False
        self.a: dict[str, Any] = {"radio": "A", "state": "free", "hz": None, "mode": None}
        self.b: dict[str, Any] = {"radio": "B", "state": "planned", "owner": "plan", "reason": ""}
        self.recordings: list[dict[str, Any]] = []
        self.stops: list[str] = []
        self.stage = "queued"
        self.longest = 600


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass

    def reply(self, body: dict, code: int = 200) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_GET(self) -> None:
        peer = self.server
        assert isinstance(peer, Radios)
        if peer.off:
            if self.path != "/v1/status" or not peer.close_status:
                self.reply({}, 503)
        elif self.path == "/v1/status":
            self.reply(
                {
                    "radios": [peer.a, peer.b],
                    "recordings": peer.recordings,
                    "longest_s": peer.longest,
                }
            )
        elif self.path == f"/v1/recordings/{PASS}":
            part = {"name": PASS, "state": peer.stage}
            self.reply({"recording": peer.recordings[0] | {"processing": [part]}})
        elif self.path == "/v1/radios/A/sound":
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.end_headers()
            with suppress(ConnectionError):
                self.wfile.write(_wav(8000))  # the service's WAV header has no final length
                while not peer.closed.wait(0.05) and not peer.off:
                    self.wfile.write(bytes(3200))
        elif self.path in ("/v1/radios/A/events", "/v1/radios/B/events"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            n = 0
            with suppress(ConnectionError):
                while not peer.closed.wait(0.1) and not peer.off:
                    db = [-90 + (i * 7 + n) % 11 + (55 if i % 43 < 3 else 0) for i in range(512)]
                    db = [level for level in db for _ in range(4)]
                    db[1024:1026] = [-10, -110]  # the same display pixel must retain the peak
                    row = {"low_hz": 99000000, "high_hz": 101000000, "db": db}
                    if self.path == "/v1/radios/A/events":
                        row["mean"] = [level - 16 for level in db]
                    self.wfile.write(f"event: spectrum\ndata: {json.dumps(row)}\n\n".encode())
                    n += 1
        else:
            self.send_error(404)

    def do_POST(self) -> None:
        peer = self.server
        assert isinstance(peer, Radios)
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/v1/radios/A/tune":
            if peer.a.get("recording") and "gain" in body:
                self.send_error(409)
                return
            peer.a.setdefault("gain", 0)
            peer.a.update(body, gains=[0, 7.5], centre_hz=100000000, usable_hz=1600000)
            if not peer.a.get("recording"):
                peer.a.update(state="listening")
            self.reply(peer.a)
        elif self.path in ("/v1/radios/A/record", "/v1/radios/B/record"):
            radio = peer.a if self.path == "/v1/radios/A/record" else peer.b
            name = PASS if not peer.recordings else f"EX-live-{radio['radio']}-next"
            radio.update(state="recording", recording=name)
            now = datetime.now(UTC).isoformat()
            peer.recordings.insert(
                0,
                dict(
                    radio,
                    id=name,
                    began=now,
                    asked=now,
                    state="running",
                    recorded_s=0,
                    parts=[],
                    **body,
                ),
            )
            self.reply({"recording": peer.recordings[0]}, 201)
        elif self.path == f"/v1/recordings/{PASS}/stop":
            peer.stops.append(self.path)
            peer.a.update(state="listening", recording=None)
            peer.recordings[0].update(
                state="partial", reason="Stopped on request.", recorded_s=4, parts=[PASS]
            )
            self.reply({"recording": peer.recordings[0]})
        else:
            self.send_error(409)


_peer: Radios


def viewer_settings(folder: Path, pg: psycopg.Connection) -> str:
    global _peer
    _peer = Radios()
    return f"live = 'http://127.0.0.1:{_peer.server_port}'\n"


@contextmanager
def service() -> Generator[Radios]:
    with _peer:
        worker = Thread(target=_peer.serve_forever)
        worker.start()
        try:
            yield _peer
        finally:
            _peer.closed.set()
            _peer.shutdown()
            worker.join(5)


def exercise(page: Page, viewer: Viewer, *, keyboard: bool) -> None:
    load(viewer, *calls.recordings())
    prepare(viewer)
    assert viewer.audio
    tone(viewer.audio / "ex-night-early.mp3", 30)
    saved = where(viewer, keys(viewer)["ex-night-early.mp3"])
    key, uid = saved.split()

    def press(name: str | re.Pattern, role: Literal["button", "link"] = "button") -> None:
        target = page.get_by_role(role, name=name, exact=isinstance(name, str))
        expect(target).to_be_enabled()
        if keyboard:
            viewer.tab_to(page, target)
            page.keyboard.press("Enter")
        else:
            target.click()

    with service() as peer:
        peer.off = True
        status = viewer.url + "api/v1/live"
        # Pause before the first page loads, so no Home retry is in flight when Live opens.
        now = datetime.now(UTC)
        page.clock.install(time=now)
        page.clock.pause_at(now + timedelta(minutes=1))
        with page.expect_response(status) as first:
            page.goto(viewer.url + "#/home")
        home_status = first.value.json()
        assert home_status["available"] is False
        # Live first draws the cached Home result. Change the offline cause so we can
        # wait for Live's own result to be drawn before advancing its retry clock.
        peer.close_status = True
        with page.expect_request(status) as opened:
            press("Live radio", "link")
        reply = opened.value.response()
        assert reply is not None
        live_status = reply.json()
        assert live_status["available"] is False
        assert live_status["reason"] != home_status["reason"]
        until(
            page,
            "reason => document.querySelector('#view').innerText.includes(reason)",
            arg=live_status["reason"],
        )
        expect(page.get_by_role("link", name="Search saved items")).to_have_attribute(
            "href", "#/search"
        )
        with page.expect_request(status) as poll:
            page.clock.fast_forward("00:01:00")
        reply = poll.value.response()
        assert reply is not None
        assert reply.json()["available"] is False, "automatic poll recovered before activation"
        # With timers still paused, only the real button can make this request.
        with page.expect_request(status) as manual:
            peer.off = False
            press("Check again")
        reply = manual.value.response()
        assert reply is not None
        assert reply.json()["available"] is True
        peer.close_status = False
        page.clock.resume()
        freq = page.get_by_label("Frequency (MHz)")
        expect(freq).to_be_enabled()
        viewer.tab_to(page, freq)
        page.keyboard.type("100.125")
        press("Tune")
        expect(page.locator("#view canvas")).to_be_visible()
        expect(page.get_by_text("Peak and mean · newest at the top")).to_be_visible()
        palette = page.get_by_label("Live palette")
        expect(palette).to_be_visible()
        if keyboard:
            viewer.tab_to(page, palette)
            page.keyboard.press("g")
            page.keyboard.press("Enter")
        else:
            palette.select_option("Grey")
        until(
            page,
            """() => {
                const c = document.querySelector('#view canvas').getContext('2d');
                const [r, g, b] = c.getImageData(550, 111, 1, 1).data;
                return r > 235 && g > 235 && b > 235;
            }""",
        )
        if folder := os.getenv("LIVE_BURST_SHOTS"):
            page.locator("#view figure").screenshot(
                path=Path(folder) / f"{viewer.theme}-live-{keyboard}.png"
            )
        play(page, saved)
        reaches(page, 0.1)
        duration = page.get_by_label("Seconds", exact=True)
        viewer.tab_to(page, duration)
        page.keyboard.press("ControlOrMeta+a")
        page.keyboard.type("120")
        press("Listen")
        expect(page.get_by_text("Hearing A", exact=True)).to_be_visible()
        expect(page.locator("#player audio")).to_have_js_property("paused", True)
        expect(duration).to_have_value("120")

        # A status change elsewhere must not interrupt an edit on A.
        mode = page.get_by_role("combobox", name="Mode", exact=True)
        viewer.tab_to(page, freq)
        page.keyboard.press("ControlOrMeta+a")
        page.keyboard.type("100.25")
        gain = page.get_by_role("combobox", name="RF gain", exact=True)
        expect(gain).to_be_enabled()
        viewer.tab_to(page, gain)
        page.keyboard.press("ArrowDown")
        viewer.tab_to(page, mode)
        page.keyboard.press("ArrowDown")
        expect(mode).to_have_value("am")
        peer.b["state"] = "opening"
        opening = re.compile("^B .*opening")
        expect(page.get_by_role("button", name=opening)).to_be_visible()
        expect(gain).to_have_value("7.5")
        expect(mode).to_be_focused()
        expect(freq).to_have_value("100.25")
        expect(mode).to_have_value("am")
        press(opening)
        expect(freq).to_have_value("")
        expect(mode).to_have_value("nfm")
        expect(duration).to_have_value("60")
        press(re.compile("^A .*listening"))
        expect(freq).to_have_value("100.25")
        expect(mode).to_have_value("am")
        expect(duration).to_have_value("120")
        press("Tune")
        expect(page.get_by_role("button", name=re.compile("^A 100.250 MHz AM"))).to_be_visible()

        assert peer.a["gain"] == 7.5

        # After Tune the service owns the channel again. The duration is still a draft.
        peer.a.update(hz=100125000, mode="nfm")
        peer.b["state"] = "planned"
        peer.longest = 90
        expect(freq).to_have_value("100.125")
        expect(mode).to_have_value("nfm")
        expect(duration).to_have_attribute("max", "90")
        expect(duration).to_have_value("120")
        assert not duration.evaluate("input => input.validity.valid")
        peer.longest = 600
        expect(duration).to_have_attribute("max", "600")
        press("Record A")
        strip = page.get_by_role("region", name="Live recordings")
        expect(strip).to_contain_text("100.125 MHz NFM")
        assert peer.recordings[0]["seconds"] == 120
        expect(duration).to_have_value("60")
        expect(strip.get_by_role("timer")).to_have_text(re.compile(r"\d+:\d\d"))
        expect(freq).to_be_enabled()
        expect(gain).to_be_disabled()
        expect(page.get_by_role("button", name="Record A")).to_be_disabled()
        viewer.tab_to(page, freq)
        page.keyboard.press("ControlOrMeta+a")
        page.keyboard.type("100.375")
        viewer.tab_to(page, mode)
        page.keyboard.press("ArrowDown")
        press("Tune")
        expect(page.get_by_role("button", name=re.compile("^A 100.375 MHz AM"))).to_be_visible()
        assert peer.a["gain"] == 7.5
        expect(strip).to_contain_text("100.125 MHz NFM")
        expect(page.get_by_role("button", name="Release")).to_be_disabled()
        press(re.compile("^B .*planned"))
        expect(page.get_by_text("Selected: B")).to_be_visible()
        expect(page.get_by_text("Hearing A", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="Record B")).to_be_disabled()
        expect(page.get_by_role("button", name="Tune", exact=True)).to_be_disabled()
        assert not peer.stops
        peer.off = True
        expect(strip).to_contain_text("Checking recording status")
        peer.off = False
        expect(strip.get_by_role("button", name="Stop A")).to_be_enabled()
        press("Home", "link")
        expect(page.get_by_role("heading", name="Home", exact=True)).to_be_visible()
        expect(strip).to_contain_text("Started")
        press("Live radio", "link")
        press(re.compile("^B .*planned"))
        press("Stop A")
        expect(strip).to_contain_text("partial")
        assert peer.stops == [f"/v1/recordings/{PASS}/stop"]
        target = strip.get_by_role("link", name="Processing")
        viewer.tab_to(page, target)
        page.keyboard.press("Enter")
        expect(page.get_by_text("Part 1: queued")).to_be_visible()
        peer.stage = "done"
        viewer.pg.execute(
            "UPDATE recording SET setup=%s WHERE uid=%s",
            (json.dumps({"capture": {"pass_name": PASS}}), uid),
        )
        press("See items from recording 1", "link")
        settled(page)
        assert f"recording={uid}" in page.url
        expect(page.locator(f'[data-key="{key}"]')).to_be_visible()
        press("Live radio", "link")
        expect(page.locator("#view canvas")).to_be_visible()
        expect(strip).to_contain_text("Stopped on request.")
        press("Dismiss")
        resume = page.get_by_role("region", name="Player").get_by_role("button", name="Resume")
        viewer.tab_to(page, resume)
        page.keyboard.press("Enter")
        expect(page.locator("#player audio")).to_have_js_property("paused", False)
        press("Listen")
        expect(page.get_by_text("Hearing A", exact=True)).to_be_visible()
        press("Record A")
        expect(strip.get_by_role("button", name="Stop A")).to_be_enabled()
        press(re.compile("^B .*planned"))
        expect(page.get_by_text("Hearing A", exact=True)).to_be_visible()
        expect(page.get_by_text("Selected: B")).to_be_visible()
        peer.b.update(state="listening", owner="live", hz=100500000, mode="nfm")
        press("Record B")
        expect(strip.get_by_role("button", name="Stop B")).to_be_enabled()
        expect(strip.get_by_role("button", name="Stop A")).to_be_enabled()
        assert [(r["radio"], r["state"]) for r in peer.recordings[:2]] == [
            ("B", "running"),
            ("A", "running"),
        ]
        press(re.compile("^A .*recording"))
        expect(gain).to_have_value("7.5")
        # Let A's event stream open before taking the service offline or shutting it down.
        expect(page.locator("#view canvas")).to_be_visible()
        if keyboard:
            # No stop request this time: the recording ends while the link is down.
            peer.off = True
            expect(strip).to_contain_text("Checking recording status")
            final = "complete" if viewer.theme == "light" else "failed"
            peer.a.update(state="listening", recording=None)
            peer.recordings[1].update(state=final, recorded_s=60 if final == "complete" else 0)
            peer.off = False
            expect(strip).to_contain_text(final)
            expect(strip.get_by_role("button", name="Stop A")).to_have_count(0)
        assert peer.stops == [f"/v1/recordings/{PASS}/stop"]
        before = peer.a.copy()
        page.keyboard.press("Control+k")
        page.keyboard.type("153.025")
        page.keyboard.press("ArrowDown")
        page.keyboard.press("ArrowDown")
        page.keyboard.press("Enter")
        expect(freq).to_have_value("153.025")
        # Wait for the new screen to attach to the stream before stopping the service.
        expect(page.locator("#view canvas")).to_be_visible()
        assert peer.a == before, "a palette jump must not retune the radio"


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keyboard=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keyboard=True)
