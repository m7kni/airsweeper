"""Drive the real viewer and player against a pair of invented radios on loopback."""

from __future__ import annotations

import json
import os
import re
import struct
import time
from collections.abc import Generator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from typing import Any, Literal
from urllib.parse import urlsplit

import numpy as np
import psycopg
from playwright.sync_api import Locator, Page, expect

from airsweeper.live.app import _wav
from airsweeper.live.waterfall import decode_frame, encode_frame
from airsweeper.synth.base import fm
from tests.viewer.data import calls, sweep
from tools.viewer.check_calls import keys, load
from tools.viewer.check_player import play, reaches, tone, until, where
from tools.viewer.check_search import prepare, settled
from tools.viewer.run import Viewer

EDITS = True  # Exercise the real export tray alongside the standalone mixer.
SOUND = True
PASS = "EX-live-A"


class Radios(ThreadingHTTPServer):
    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.closed = Event()
        self.slow_poll = Event()
        self.resume_poll = Event()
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
            if peer.slow_poll.is_set():
                peer.slow_poll.clear()
                # The browser has cancelled this poll before releasing us.
                peer.resume_poll.wait(15)
                return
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
                self.wfile.write(_wav(8000))
                while not peer.closed.wait(0.05) and not peer.off:
                    self.wfile.write(bytes(3200))
        elif self.path in ("/v1/radios/A/audio", "/v1/radios/A/audio?stereo=1"):
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.end_headers()
            samples = fm(np.full(320, 700.0), 16000).real
            pcm = (samples * 8192).astype("<i2").tobytes()
            wide = fm(np.full(960, 900.0), 48000).real * 13_107
            stereo = np.column_stack((np.zeros_like(wide), wide)).astype("<i2").tobytes()
            with suppress(ConnectionError):
                while not peer.closed.wait(0.02) and not peer.off:
                    for slot, current in enumerate((peer.a, peer.a.get("second") or {})):
                        if self.path.endswith("?stereo=1") and current.get("mode") == "wfm":
                            for block in (stereo[:3200], stereo[3200:]):
                                self.wfile.write(
                                    struct.pack("<IBI", len(block) + 5, 0x80 | slot, 48000) + block
                                )
                        else:
                            self.wfile.write(struct.pack("<IBI", 645, slot, 16000) + pcm)
        elif self.path in (
            "/v1/radios/A/waterfall",
            "/v1/radios/B/waterfall",
            "/v1/radios/A/events",
            "/v1/radios/B/events",
        ):
            events = self.path.endswith("/events")
            self.send_response(200)
            self.send_header(
                "Content-Type", "text/event-stream" if events else "application/octet-stream"
            )
            self.end_headers()
            n = 0
            with suppress(ConnectionError):
                while not peer.closed.wait(0.06) and not peer.off:
                    db = [-90 + (i * 7 + n) % 11 + (55 if i % 43 < 3 else 0) for i in range(512)]
                    db = [level for level in db for _ in range(4)]
                    db[1024:1026] = [-10, -110]  # the same display pixel must retain the peak
                    centre = 150000000 if "/B/" in self.path else 100000000
                    if events:
                        event = {"low_hz": centre - 1000000, "high_hz": centre + 1000000, "db": db}
                        if "/A/" in self.path:
                            event["mean"] = [level - 16 for level in db]
                        self.wfile.write(f"event: spectrum\ndata: {json.dumps(event)}\n\n".encode())
                        n += 1
                        continue
                    row = encode_frame(
                        sequence=n,
                        centre_hz=centre,
                        rate_hz=2000000,
                        peak_db=db,
                        mean_db=[p - 5 for p in db],
                    )
                    self.wfile.write(struct.pack("<I", len(row)) + row)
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
            if body.get("slot") == 1:
                peer.a["second"] = None if body.get("remove") else body
                peer.a["levels"] = [
                    {"dbfs": -36, "squelched": False},
                    {"dbfs": -62, "squelched": body.get("squelch_dbfs", -160) > -62},
                ]
                self.reply(peer.a)
                return
            peer.a["vfo"] = body.get("slot") == 0
            peer.a.setdefault("gain", 0)
            peer.a["width_hz"] = body.get("width_hz", 12500)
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


def legacy_settings(folder: Path, pg: psycopg.Connection) -> str:
    global _peer
    _peer = Radios()
    return f"live = 'http://127.0.0.1:{_peer.server_port}'\n"


def viewer_settings(folder: Path, pg: psycopg.Connection) -> str:
    return legacy_settings(folder, pg) + "live_streams = true\n"


@contextmanager
def service() -> Generator[Radios]:
    with _peer:
        worker = Thread(target=_peer.serve_forever)
        worker.start()
        try:
            yield _peer
        finally:
            _peer.resume_poll.set()
            _peer.closed.set()
            _peer.shutdown()
            worker.join(5)


def _shot(page: Page, viewer: Viewer, state: str, *, viewport: bool = False) -> None:
    if directory := os.environ.get("LIVE_SHOTS"):
        page.screenshot(
            path=Path(directory) / f"{state}-{viewer.theme}.png",
            full_page=not viewport
            and state not in {"live", "player", "missed-poll", "legacy-resumed"},
        )


def mixer_with_exports(page: Page, viewer: Viewer) -> list[str]:
    """The mixer stays reachable when the export tray switches between docked and in-flow."""
    page.set_viewport_size({"width": 1100, "height": 740})
    notice = page.get_by_role("button", name="Dismiss queue notice")
    viewer.tab_to(page, notice, most=300)
    page.keyboard.press("Enter")
    pick = page.locator("#view .pick input").first
    viewer.tab_to(page, pick, most=300)
    page.keyboard.press("Space")
    export = page.get_by_role("button", name="Export 1 item", exact=True)
    dialog = page.get_by_role("dialog", name="Export 1 item")
    tray = page.get_by_role("region", name="Exports", exact=True)
    dismiss = tray.get_by_role("button", name="Dismiss the export of 1 item")
    # Enough real cards to push the mixer wholly off the short viewport if they are counted.
    for _ in range(3):
        expect(export).to_be_enabled()
        if not export.evaluate("node => node === document.activeElement"):
            viewer.tab_to(page, export, most=300)
        page.keyboard.press("Enter")
        viewer.tab_to(page, dialog.get_by_role("button", name="Export", exact=True))
        with page.expect_download(timeout=20_000):
            page.keyboard.press("Enter")
    expect(dismiss).to_have_count(3)

    failures = []

    def tab_and_check(control: Locator, problem: str) -> None:
        viewer.tab_to(page, control, most=300)
        # A focused but offscreen or covered element cannot be used as a visible control.
        accessible = control.evaluate("""node => {
            const {left, top, width, height} = node.getBoundingClientRect();
            return node.contains(document.elementFromPoint(left + width / 2, top + height / 2));
        }""")
        if not accessible:
            failures.append(problem)

    dock = page.get_by_role("group", name="Live sound", exact=True)
    stop = dock.get_by_role("button", name="Stop A audio", exact=True)
    for width, height in ((1100, 740), (900, 360), (320, 640)):
        page.set_viewport_size({"width": width, "height": height})
        tab_and_check(stop, f"Live mixer Stop is not visible with exports at {width}x{height}")
        _shot(page, viewer, f"exports-{width}x{height}", viewport=True)
    for _ in range(2):
        viewer.tab_to(page, dismiss.first, most=300)
        page.keyboard.press("Enter")
    expect(dismiss).to_have_count(1)
    tab_and_check(dismiss, "Last export Dismiss is obscured by the live mixer at 320x640")
    _shot(page, viewer, "focus-last-export", viewport=True)
    page.keyboard.press("Enter")
    expect(tray).to_have_count(0)

    quick = page.get_by_role("navigation", name="Quick links")
    for name in ("Home", "Search", "Calls", "Live", "More"):
        role = "button" if name == "More" else "link"
        tab_and_check(
            quick.get_by_role(role, name=name, exact=True),
            f"Quick link {name} is obscured by the live mixer at 320x640",
        )
        if name == "Live":
            _shot(page, viewer, "focus-end-link", viewport=True)
    return failures


def compact_focus(page: Page, viewer: Viewer, peer: Radios) -> None:
    """Tab through the tuner during real polls, then take the live mix to Search and back."""

    def press(name: str) -> None:
        control = page.get_by_role("button", name=name, exact=True)
        expect(control).to_be_enabled()
        if not control.evaluate("node => node === document.activeElement"):
            viewer.tab_to(page, control, most=300)
        page.keyboard.press("Enter")

    page.set_viewport_size({"width": 320, "height": 640})
    press("Clear the queue and close the player")
    recording = next(one for one in peer.recordings if one["radio"] == "A")
    peer.a.update(
        state="recording",
        recording=recording["id"],
        vfo=True,
        second={"hz": 100500000, "mode": "cw"},
    )
    peer.recordings[0].update(state="complete")  # Only A is now recording.
    peer.b.update(state="planned", recording=None)
    recording.update(state="running", began=datetime.now(UTC).isoformat(), recorded_s=0)
    timer = page.get_by_role("timer", name="Elapsed recording time for radio A")
    expect(timer).to_have_text(re.compile(r"\d+:\d\d"))
    started = timer.inner_text()
    failures = []

    controls: tuple[
        tuple[Literal["slider", "button", "spinbutton", "combobox"], str | re.Pattern], ...
    ] = (
        ("slider", re.compile("^Squelch 1")),
        ("button", "Tune"),
        ("spinbutton", "VFO 2 MHz"),
        ("combobox", "VFO 2 mode"),
        ("slider", re.compile("^Squelch 2")),
        ("button", "Tune VFO 2"),
    )
    for i, (role, name) in enumerate(controls, 1):
        control = page.get_by_role(role, name=name, exact=isinstance(name, str))
        expect(control).to_be_enabled()
        viewer.tab_to(page, control)
        state = "opening" if i % 2 else "planned"
        # Advancing the recording and changing a peer card distinguish a real poll redraw
        # from the timer's own text-only updates.
        recording["recorded_s"] = i * 2
        peer.b["state"] = state
        expect(page.get_by_role("button", name=re.compile(f"^B .*{state}$"))).to_be_visible()
        if not control.evaluate("node => node === document.activeElement"):
            failures.append(
                f"Recording poll lost focus: {name if isinstance(name, str) else name.pattern}"
            )
    assert timer.inner_text() != started, "The recording clock did not advance"
    _shot(page, viewer, "focus-tuner", viewport=True)

    def visit(name: str) -> None:
        control = page.locator("#bottom").get_by_role("link", name=name, exact=True)
        viewer.tab_to(page, control, most=200)
        page.keyboard.press("Enter")

    dock = page.get_by_role("group", name="Live sound", exact=True)
    press("Listen")
    press("Listen to VFO 2")
    expect(page.get_by_text("Hearing A, A VFO 2", exact=True)).to_be_visible()
    visit("Search")
    settled(page)
    expect(page.locator("#player")).to_be_hidden()
    expect(dock).to_be_visible()
    search = page.locator("#view")
    for name, control in (
        ("Map", search.get_by_role("button", name="Map", exact=True)),
        ("Export", search.get_by_role("button", name=re.compile("^Export .* match"))),
        ("Make a rule", search.get_by_role("button", name="Make a rule", exact=True)),
        ("Listening test", search.get_by_role("button", name="Listening test", exact=True)),
        ("result checkbox", search.get_by_role("checkbox").first),
        ("result button", search.locator(".row-main").first),
    ):
        expect(control).to_be_visible()
        viewer.tab_to(page, control, most=200)
        if control.evaluate("""node => {
            const a = node.getBoundingClientRect();
            const b = document.querySelector('[aria-label="Live sound"]').getBoundingClientRect();
            return a.bottom > b.top && a.top < b.bottom && a.right > b.left && a.left < b.right;
        }"""):
            failures.append(f"Live mixer obscured focused Search control: {name}")
    _shot(page, viewer, "focus-dock", viewport=True)
    failures.extend(mixer_with_exports(page, viewer))

    press("Stop A audio")
    second = dock.get_by_role("button", name="Stop A VFO 2 audio", exact=True)
    if not second.evaluate("node => node === document.activeElement"):
        failures.append("Stopping one live track did not focus the remaining Stop button")
    press("Stop A VFO 2 audio")
    expect(dock).to_be_hidden()
    if page.evaluate("document.activeElement === document.body"):
        failures.append("Stopping the last live track on Search dropped focus to BODY")

    visit("Live")
    press("Listen")
    expect(dock).to_be_visible()
    press("Stop A audio")
    expect(dock).to_be_hidden()
    if page.evaluate("document.activeElement === document.body"):
        failures.append("Stopping the last live track on Live dropped focus to BODY")
    assert not failures, "\n".join(failures)


def exercise(page: Page, viewer: Viewer, *, keyboard: bool) -> None:
    load(viewer, *calls.recordings())
    prepare(viewer)
    assert viewer.audio
    tone(viewer.audio / "ex-night-early.mp3", 30)
    saved = where(viewer, keys(viewer)["ex-night-early.mp3"])
    key, uid = saved.split()

    def press(
        name: str | re.Pattern,
        role: Literal["button", "link"] = "button",
        *,
        backwards: bool = False,
    ) -> None:
        target = page.get_by_role(role, name=name, exact=isinstance(name, str))
        expect(target).to_be_enabled()
        if keyboard:
            if backwards:
                for _ in range(100):
                    page.keyboard.press("Shift+Tab")
                    if target.evaluate("node => node === document.activeElement"):
                        break
                expect(target).to_be_focused()
            else:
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
        sockets = []
        page.on("websocket", sockets.append)
        with page.expect_websocket() as opened_socket:
            press("Tune")
        waterfall = opened_socket.value
        assert waterfall.url.endswith("/radios/A/waterfall")
        frames = []

        def received(data: bytes | str) -> None:
            assert isinstance(data, bytes)
            frames.append((time.monotonic(), decode_frame(data)))

        waterfall.on("framereceived", received)
        expect(page.locator("#view canvas")).to_be_visible()
        until(page, "() => document.querySelector('#view canvas').width > 0")
        while len(frames) < 16:
            waterfall.wait_for_event("framereceived", timeout=2000)
        assert frames[15][0] - frames[0][0] <= 1.5
        assert frames[15][1].sequence > frames[0][1].sequence
        assert frames[0][1].peak[0] == frames[0][1].mean[0] + 5
        expect(page.locator("#view figcaption")).to_have_text(
            "Peak (solid) · Mean (dashed) · newest at the top"
        )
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
        if not keyboard:
            canvas = page.locator("#view canvas")
            canvas.scroll_into_view_if_needed()
            box = canvas.bounding_box()
            assert box
            x, y = box["x"] + box["width"] * 0.625, box["y"] + 30
            page.mouse.click(x, y)
            expect(freq).not_to_have_value("100.125")
            assert abs(peer.a["hz"] - 100250000) < 3000
            tuned = peer.a["hz"]
            for name in ("Waterfall zoom", "Waterfall pan"):
                control = page.get_by_label(name)
                control.press("ArrowRight")
            assert peer.a["hz"] == tuned
            page.get_by_label("Waterfall zoom").press("Home")
            canvas.scroll_into_view_if_needed()
            box = canvas.bounding_box()
            assert box
            y = box["y"] + 30
            edge = box["x"] + box["width"] * (tuned + 6250 - 99000000) / 2000000
            page.mouse.move(edge, y)
            page.mouse.down()
            page.mouse.move(edge + 5, y)
            with page.expect_response(re.compile("/radios/A/tune$")):
                page.mouse.up()
            assert peer.a["width_hz"] > 12500 and peer.a["hz"] == tuned
            width = peer.a["width_hz"]
            page.get_by_role("slider", name=re.compile("^Squelch 1")).press("ArrowRight")
            with page.expect_response(re.compile("/radios/A/tune$")):
                press("Tune")
            assert peer.a["width_hz"] == width, "Changing squelch reset the passband"
            freq.fill("100.125")
            press("Tune")
            expect(freq).to_have_value("100.125")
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
        mix = page.get_by_role("group", name="Live A", exact=True)
        if not keyboard:
            until(
                page, "() => Number(document.querySelector('[data-rendered]').dataset.peak) > 0.2"
            )
            rendered = int(mix.get_attribute("data-rendered") or 0)
            press("Search", "link")
            settled(page)
            until(
                page,
                "n => Number(document.querySelector('[data-rendered]').dataset.rendered) > n",
                arg=rendered,
            )
            play(page, saved)
            reaches(page, 0.2)
            expect(mix).to_have_attribute("data-gain", "0.12")
            _shot(page, viewer, "player")
            page.locator("#player audio").evaluate("audio => audio.pause()")
            expect(mix).to_have_attribute("data-gain", "1.00")
            press("Live radio", "link")
            expect(page.get_by_text("Hearing A", exact=True)).to_be_visible()
            viewer.tab_to(page, duration)
            page.keyboard.press("ControlOrMeta+a")
            page.keyboard.type("120")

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
        if keyboard:
            # A lost status request must hide stale controls, not stop either socket.
            before = len(sockets)
            open_streams = [s for s in sockets if not s.is_closed()]
            assert sorted(urlsplit(s.url).path.rsplit("/", 1)[1] for s in open_streams) == [
                "audio",
                "waterfall",
            ]
            try:
                with page.expect_event(
                    "requestfailed", lambda req: req.url == status, timeout=12000
                ):
                    peer.slow_poll.set()
                assert not peer.slow_poll.is_set()
                expect(strip).to_contain_text("Checking recording status")
                expect(strip.get_by_role("button", name="Stop A")).to_have_count(0)
                expect(gain).to_be_disabled()
                frame = int(mix.get_attribute("data-rendered") or 0)
                until(
                    page,
                    "n => Number(document.querySelector('[data-rendered]').dataset.rendered) > n",
                    arg=frame,
                )
                chart = next(s for s in open_streams if s.url.endswith("/waterfall"))
                assert decode_frame(chart.wait_for_event("framereceived", timeout=2000)).peak
                _shot(page, viewer, "missed-poll")
            finally:
                peer.resume_poll.set()
            expect(strip.get_by_role("button", name="Stop A")).to_be_enabled()
            assert len(sockets) == before and not any(s.is_closed() for s in open_streams)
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
        hit = page.locator(f'[data-key="{key}"]')
        expect(hit).to_be_visible()
        if not keyboard:
            hit.locator(".row-main").click()
            tune = page.locator("#panel").get_by_role("link", name="Tune live")
            expect(tune).to_have_attribute("href", "#/live?hz=451100000")
            _shot(page, viewer, "search")
            tune.click()
            expect(freq).to_have_value("451.1")
            assert peer.a["hz"] == 100375000, "a shared address alone must not move the radio"
            page.go_back()
            press("See the signal", "link")
            expect(page.get_by_role("heading", name="Signal workbench")).to_be_visible()
            expect(page.get_by_role("link", name="Tune live")).to_have_attribute(
                "href", "#/live?hz=451100000"
            )
            _shot(page, viewer, "workbench")
            press("Tune live", "link")
            expect(freq).to_have_value("451.1")
            page.goto(viewer.url + "#/sweep?hz=150000000")
            lookup = page.locator(".sweep-lookup").get_by_role("link", name="Tune live")
            expect(lookup).to_have_attribute("href", "#/live?hz=150000000")
            _shot(page, viewer, "sweep")
            lookup.click()
            expect(freq).to_have_value("150")
            assert peer.a["hz"] == 100375000
            page.goto(f"{viewer.url}#/calls?item={key}&rec={uid}")
            expect(tune).to_have_attribute("href", "#/live?hz=451100000")
            _shot(page, viewer, "calls")
            tune.click()
            expect(freq).to_have_value("451.1")
        # From the new page heading the sidebar is backwards, before the results and player.
        press("Live radio", "link", backwards=True)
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
        sweep.fill(viewer.pg)
        peer.b.update(
            state="listening",
            owner="live",
            hz=150000000,
            mode="nfm",
            centre_hz=150000000,
            usable_hz=1600000,
        )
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
        if not keyboard:
            page.get_by_label("VFO 2 MHz").fill("100.5")
            page.get_by_label("VFO 2 mode").select_option("cw")
            page.get_by_role("slider", name=re.compile("^Squelch 2")).press("End")
            press("Tune VFO 2")
            expect(page.get_by_text(re.compile("VFO 2: -62 dBFS · squelched"))).to_be_visible()
            assert peer.a["second"]["mode"] == "cw" and peer.a["hz"] == 100375000
            press("Listen to VFO 2")
            expect(page.get_by_text("Hearing A, A VFO 2", exact=True)).to_be_visible()
            page.get_by_label("VFO 2 mode").select_option("wfm")
            page.get_by_role("slider", name=re.compile("^Squelch 2")).press("Home")
            press("Tune VFO 2")
            expect(page.get_by_role("button", name="Silence VFO 2")).to_be_enabled()
            wide_mix = page.get_by_role("group", name="Live A VFO 2", exact=True)
            expect(wide_mix).to_have_attribute("data-peak", re.compile(r"^0\.(3[5-9]|4[0-9])$"))
            expect(page.get_by_text("Hearing A, A VFO 2", exact=True)).to_be_visible()
            press("Show tuned radios together")
            expect(page.get_by_role("img", name="Live spectrum and waterfall")).to_have_count(2)
            expect(page.get_by_text("UK plan: FM radio", exact=False).first).to_be_visible()
            expect(page.get_by_text("Latest sweep: 2 marks", exact=False)).to_be_visible()
            page.locator(".live-wall").scroll_into_view_if_needed()
            _shot(page, viewer, "live")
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
        if keyboard:
            compact_focus(page, viewer, peer)
        else:
            peer.a.update(
                driver="sdrplay",
                gains=[],
                gain=None,
                second=None,
                rfgr=2,
                ifgr=40,
                rf_steps=[{"step": 2, "db": 19}, {"step": 1, "db": 24}],
            )
            rf = page.get_by_role("combobox", name="RF attenuation")
            intermediate = page.get_by_role("spinbutton", name="IF attenuation")
            expect(rf).to_be_disabled()
            expect(intermediate).to_be_disabled()
            expect(gain).to_have_count(0)
            peer.a.update(state="listening", recording=None)
            peer.recordings[1].update(state="complete", recorded_s=60)
            expect(rf).to_be_enabled()
            expect(rf).to_have_value("2")
            expect(rf.locator("option").first).to_contain_text("19 dB")
            expect(intermediate).to_have_value("40")
            rf.select_option("1")
            intermediate.fill("27")
            with page.expect_response(re.compile("/radios/A/tune$")) as response:
                press("Tune")
            sent = response.value.request.post_data_json
            assert isinstance(sent, dict)
            assert (sent["rfgr"], sent["ifgr"]) == (1, 27) and "gain" not in sent
            expect(page.get_by_text(re.compile("Applied: RF step 1.*IF 27 dB"))).to_be_visible()
            peer.a.update(ifgr=None)
            expect(intermediate).to_have_count(0)
            rf.select_option("2")
            with page.expect_response(re.compile("/radios/A/tune$")) as response:
                press("Tune")
            sent = response.value.request.post_data_json
            assert isinstance(sent, dict)
            assert sent["rfgr"] == 2 and "ifgr" not in sent and "gain" not in sent


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keyboard=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keyboard=True)
