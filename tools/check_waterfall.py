"""Prove both waterfall routes in headless Chromium against generated loopback data."""

from __future__ import annotations

import socket
import threading
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import uvicorn
from playwright.sync_api import Page, expect, sync_playwright

from airsweeper.catalogue import Analysis, Catalogue, Observed
from airsweeper.config import Config
from airsweeper.model import Candidate, Certainty, Span
from airsweeper.naming import Named
from airsweeper.sigmf import Reader, write_meta
from airsweeper.storage import Folder, survey_path
from airsweeper.survey import make_survey
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement, mix, write_scene
from airsweeper.web import create_app
from tools.viewer.check_player import until

CENTRE = 200_000_000
BURST = CENTRE + 75_000
RATE = 4_800_000
EDGES = (BURST - 240_000, BURST + 240_000)
LATER_EDGES = (BURST - 140_000, BURST + 125_000)

# Observe real drawing calls and delay delivery, not generation, of one genuine HTTP reply.
WATCH = """() => {
  const get = window.fetch.bind(window);
  window.waterfalls = [];
  window.fetch = async (...args) => {
    if (!args[0].startsWith('api/waterfall/')) return get(...args);
    const entry = {url: args[0]};
    const wait = window.holdWaterfall && new Promise((resolve) => { entry.release = resolve; });
    window.holdWaterfall = false;
    waterfalls.push(entry);
    const reply = await get(...args);
    const {levels, ...data} = await reply.clone().json();
    Object.assign(entry, {data, levels, ok: reply.ok});
    if (wait) await wait;
    const json = reply.json.bind(reply);
    reply.json = async () => {
      const result = await json();
      entry.consumed = true;
      return result;
    };
    return reply;
  };
  window.plots = new WeakMap();
  for (const method of ['drawImage', 'fillText', 'fillRect']) {
    const draw = CanvasRenderingContext2D.prototype[method];
    CanvasRenderingContext2D.prototype[method] = function (...args) {
      if (method === 'drawImage') plots.set(this.canvas, {image: args.slice(1), text: [], rect: []});
      const plot = plots.get(this.canvas);
      if (plot && method === 'fillText') plot.text.push(args);
      if (plot && method === 'fillRect') plot.rect.push(args);
      return draw.apply(this, args);
    };
  }
  document.addEventListener('pointerdown', (event) => { window.lastPointerId = event.pointerId; });
  document.addEventListener('pointermove', (event) => {
    window.pointer = [event.clientX, event.clientY];
  });
}"""


def make_fixture(root: Path) -> Folder:
    folder = Folder(root)
    folder.make()
    carrier = generators()["carrier"]
    with closing(Catalogue(folder.catalogue)) as db:
        for i, (name, extent, seconds, level) in enumerate(
            (("first-visit", EDGES, 1.2, 5), ("later-visit", LATER_EDGES, 1.5, 3)),
            1,
        ):
            iq = mix(
                [Placement(carrier, BURST, level, start_s=0.3, seconds=0.4)],
                CENTRE,
                RATE,
                seconds,
                np.random.default_rng(i),
            )
            meta = write_scene(
                folder.recordings, name, iq, CENTRE, RATE, start=f"2000-01-0{i}T12:00:00Z"
            )
            meta = replace(meta, gaps=((RATE * 9 // 10, RATE // 20),), dropped=RATE // 20)
            write_meta(folder.recordings, meta)
            with Reader(folder.recordings, meta) as reader:
                make_survey(reader, burst_map=False).save(survey_path(root, name))
            # Declare the observation bounds independently of detection, with room to clip its marker.
            candidate = Candidate(0, *extent, BURST, level, level, 1, (Span(0.3, 0.7),))
            heard = Observed(candidate, Named("carrier", Certainty.MEASURED), None, (), True)
            db.store(db.add_recording(meta, 0), Analysis("fixture", 1, 1, -90, 0, 0, (), (heard,)))
    return folder


def response(page: Page, index: int, *, held: bool = False) -> dict:
    ready = "data" if held else "consumed"
    until(page, f"i => waterfalls[i]?.{ready}", arg=index)
    entry = page.evaluate("i => waterfalls[i]", index)
    assert entry["ok"], entry["data"]
    return entry["data"]


def plot(page: Page) -> dict:
    return page.locator("canvas").evaluate("canvas => plots.get(canvas)")


def point(page: Page, data: dict, hz: float, seconds: float) -> tuple[int, int]:
    left, top, width, height = plot(page)["image"]
    box = page.locator("canvas").bounding_box()
    assert box is not None
    return (
        round(box["x"] + left + (hz - data["low"]) / (data["high"] - data["low"]) * width),
        round(box["y"] + top + seconds / data["seconds"] * height),
    )


def geometry(page: Page, data: dict, edges: tuple[int, int] | None) -> None:
    canvas = page.get_by_role("img", name="Waterfall", exact=False)
    duration = f"{data['seconds']:.2f}".rstrip("0").rstrip(".")
    expect(canvas).to_have_attribute(
        "aria-label",
        f"Waterfall from {data['low'] / 1e6:.4f} to {data['high'] / 1e6:.4f} MHz over {duration} seconds",
    )
    drawn = plot(page)
    left, top, width, height = drawn["image"]
    px = lambda hz: left + (hz - data["low"]) / (data["high"] - data["low"]) * width
    assert data["gaps"] == [[0.9, 0.05]]
    gap, *marks = drawn["rect"]
    assert gap == [left, top + 0.9 / data["seconds"] * height, width, 1]
    assert len(marks) == (1 if edges else 0)
    if edges:
        (x, y, w, _) = marks[0]
        assert y < top and abs(x - max(left, px(edges[0]))) < 1
        assert abs(x + w - min(left + width, px(edges[1]))) < 1
    frequency = [(float(text), x) for text, x, y in drawn["text"] if y > top + height]
    assert len(frequency) >= 2 and all(abs(px(mhz * 1e6) - x) < 1 for mhz, x in frequency)
    assert any(
        text == "0.5 s" and abs(y - (top + 0.5 / data["seconds"] * height)) < 1
        for text, _, y in drawn["text"]
    )


def contrast(page: Page, data: dict) -> int:
    return page.locator("canvas").evaluate(
        """(canvas, [fx, active, quiet]) => {
          const [left, top, w, h] = plots.get(canvas).image;
          const scale = devicePixelRatio;
          const pen = canvas.getContext('2d');
          const light = (y) => pen.getImageData(Math.floor((left + fx * w) * scale),
            Math.floor((top + y * h) * scale), 1, 1).data.slice(0, 3).reduce((a, b) => a + b);
          return light(active) - light(quiet);
        }""",
        [
            (BURST - data["low"]) / (data["high"] - data["low"]),
            0.5 / data["seconds"],
            0.15 / data["seconds"],
        ],
    )


def drag(page: Page, data: dict, start: int, end: int, *, cancel: bool = False) -> None:
    x, y = point(page, data, start, 0.5)
    to, _ = point(page, data, end, 0.5)
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(to, y, steps=3)
    if cancel:
        expect(page.locator(".select")).to_be_visible()
        page.locator("canvas").evaluate("canvas => canvas.releasePointerCapture(lastPointerId)")
    page.mouse.up()
    expect(page.locator(".select")).to_be_hidden()


def hover(page: Page, data: dict, index: int, *, snapshot: bool = False) -> str:
    page.mouse.move(*point(page, data, BURST, 0.5))
    actual = page.locator(".tip").inner_text()
    if not snapshot:
        expected = page.locator("canvas").evaluate(
            """(canvas, index) => {
              const [left, top, width, height] = plots.get(canvas).image;
              const box = canvas.getBoundingClientRect();
              const [x, y] = pointer;
              const {data: d, levels} = waterfalls[index];
              const fx = (x - box.x - left) / width, fy = (y - box.y - top) / height;
              const cell = atob(levels).charCodeAt(Math.floor(fy * d.rows) * d.columns + Math.floor(fx * d.columns));
              return `${((d.low + fx * (d.high - d.low)) / 1e6).toFixed(4)} MHz at ${(fy * d.seconds).toFixed(1)} s: ${((cell - d.zero) * d.step_db).toFixed(1)} dB over the noise`;
            }""",
            index,
        )
        assert actual == expected, (actual, expected)
    return actual


def exercise(page: Page, url: str, signal: bool) -> None:
    page.set_default_timeout(4000)
    page.add_init_script(f"({WATCH})()")
    faults = []
    page.on("pageerror", lambda error: faults.append(str(error)))
    route = "signal" if signal else "recordings"
    edges = EDGES if signal else None
    page.goto(f"{url}/#/{route}/1")
    original = response(page, 0)
    expect(page.locator("canvas")).to_be_visible()
    page.locator("canvas").scroll_into_view_if_needed()
    geometry(page, original, edges)
    assert page.evaluate("waterfalls.length") == 1
    base = contrast(page, original)
    ceiling = page.get_by_role("slider", name="Ceiling (dB)")
    ceiling.fill("6.5")
    ceiling.press("ArrowLeft")
    expect(ceiling).to_have_value("6")
    improved = contrast(page, original)
    assert improved > 150 and improved > base * 3, (base, improved)
    floor = page.get_by_role("slider", name="Floor (dB)")
    floor.fill("10")
    expect(floor).to_have_value("5.5")
    page.get_by_role("button", name="Reset scale").click()
    assert contrast(page, original) == base
    assert page.evaluate("waterfalls.length") == 1

    drag(page, original, BURST - 160_000, BURST + 320_000, cancel=True)
    assert page.evaluate("waterfalls.length") == 1
    page.evaluate("window.holdWaterfall = true")
    drag(page, original, BURST - 560_000, BURST - 360_000)
    old = response(page, 1, held=True)
    drag(
        page, original, BURST + 320_000, BURST - 160_000
    )  # Reverse drag still sends ordered bounds.
    zoom = response(page, 2)
    assert abs(zoom["low"] - (BURST - 160_000)) < 3000
    assert abs(zoom["high"] - (BURST + 320_000)) < 3000
    assert old["high"] < zoom["low"]
    coarse = (original["high"] - original["low"]) / original["columns"]
    fine = (zoom["high"] - zoom["low"]) / zoom["columns"]
    assert (
        fine < coarse * 0.8
        and zoom["rows"] == original["rows"]
        and zoom["seconds"] == original["seconds"]
    )
    geometry(page, zoom, edges)
    start = page.get_by_label("From (MHz)")
    end = page.get_by_label("To (MHz)")
    assert float(start.input_value()) == zoom["low"] / 1e6
    assert float(end.input_value()) == zoom["high"] / 1e6
    tip = hover(page, zoom, 2)
    page.keyboard.press("Escape")
    expect(page.locator(".tip")).to_be_hidden()
    page.mouse.move(*point(page, zoom, BURST, 0.4))
    expect(page.locator(".tip")).to_be_visible()
    page.mouse.move(*point(page, zoom, BURST, -0.04))
    expect(page.locator(".tip")).to_be_hidden()
    page.evaluate("waterfalls[1].release()")
    response(page, 1)
    geometry(page, zoom, edges)
    assert hover(page, zoom, 2, snapshot=True) == tip
    page.get_by_role("button", name="Reset zoom").click()
    geometry(page, original, edges)
    assert page.evaluate("waterfalls.length") == 3

    if signal:
        drag(page, original, BURST + 350_000, BURST + 570_000)
        geometry(page, response(page, 3), None)  # A fully off-screen marker must not be painted.
        page.get_by_role("button", name="Reset zoom").click()
        page.evaluate("window.holdWaterfall = true")
        drag(page, original, BURST - 160_000, BURST + 320_000)
        response(page, 4, held=True)
        visit = page.locator("details").filter(has_text="later-visit")
        visit.locator("summary").click()
        visit.get_by_role("button", name="Show waterfall", exact=False).click()
        latest = response(page, 5)
        expect(page.get_by_role("status").filter(has_text="Showing visit")).to_contain_text(
            "later-visit"
        )
        page.evaluate("waterfalls[4].release()")
        response(page, 4)
        geometry(page, latest, LATER_EDGES)
        assert latest["recording"] == 2 and page.evaluate("waterfalls.length") == 6
        race = "late range and old visit discarded"
    else:
        page.evaluate("window.holdWaterfall = true")
        drag(page, original, BURST - 160_000, BURST + 320_000)
        response(page, 3, held=True)
        page.get_by_role("button", name="Reset zoom").click()
        page.evaluate("waterfalls[3].release()")
        response(page, 3)
        geometry(page, original, None)
        assert page.evaluate("waterfalls.length") == 4
        race = "late range and reply after reset discarded"

    index = page.evaluate("waterfalls.length")
    start.fill("200.2")
    start.press("Tab")
    expect(end).to_be_focused()
    end.fill("200.1")
    end.press("Enter")
    expect(page.get_by_role("status").filter(has_text="below")).to_be_visible()
    assert page.evaluate("waterfalls.length") == index
    start.fill("200.01")
    start.press("Enter")
    typed = response(page, index)
    assert abs(typed["low"] - 200_010_000) < 3000 and abs(typed["high"] - 200_100_000) < 3000
    geometry(page, typed, LATER_EDGES if signal else None)
    expect(start).to_be_focused()
    page.get_by_role("button", name="Reset zoom").press("Enter")
    reset = latest if signal else original
    geometry(page, reset, LATER_EDGES if signal else None)
    assert float(start.input_value()) == reset["low"] / 1e6
    assert float(end.input_value()) == reset["high"] / 1e6
    assert not faults, faults
    print(
        f"/{route}/1: burst contrast {base} -> {improved}; scale requests 1 -> 1; "
        f"{coarse:.0f} -> {fine:.0f} Hz/column; {tip}; gaps, marks and axes checked; {race}; "
        f"{page.evaluate('waterfalls.length')} waterfall requests total"
    )


def main() -> None:
    with (
        TemporaryDirectory() as scratch,
        closing(socket.socket()) as sock,
        sync_playwright() as playwright,
    ):
        folder = make_fixture(Path(scratch))
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        server = uvicorn.Server(uvicorn.Config(create_app(folder, Config()), log_level="warning"))
        serving = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        serving.start()
        try:
            url = f"http://127.0.0.1:{sock.getsockname()[1]}"
            browser = playwright.chromium.launch()
            try:
                for theme in ("light", "dark"):
                    with browser.new_context(
                        viewport={"width": 1500, "height": 1100},
                        device_scale_factor=2,
                        color_scheme=theme,
                    ) as context:
                        for signal in (False, True):
                            exercise(context.new_page(), url, signal)
            finally:
                browser.close()
        finally:
            server.should_exit = True
            serving.join(timeout=5)
            assert not serving.is_alive(), "Loopback server did not stop"


if __name__ == "__main__":
    main()
