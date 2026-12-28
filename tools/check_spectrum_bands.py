"""Drive the Spectrum page in Chromium with a generated sweep and a custom band plan."""

from __future__ import annotations

import re
import socket
import threading
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit

import numpy as np
import uvicorn
from playwright.sync_api import Page, expect, sync_playwright

from airsweeper.catalogue import Analysis, Catalogue, Observed
from airsweeper.config import Config
from airsweeper.model import Candidate, Certainty
from airsweeper.naming import Named
from airsweeper.sigmf import Reader
from airsweeper.storage import Folder, survey_path
from airsweeper.survey import make_survey
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement, mix, write_scene
from airsweeper.web import create_app
from tools.viewer.check_player import until

LEFT, RIGHT = 20_000_000, 30_000_000
RATE, USABLE = 2_400_000, 2_000_000
SHORT = "Bridge"
LONG = "A deliberately long allocation name from the generated plan"
BANDS = [(19_750_000, 20_250_000, LONG), (20_250_000, 30_500_000, SHORT)]

# Observe real canvas output and pause delivery of one real bands response on demand.
WATCH = """() => {
  const request = window.fetch.bind(window);
  window.fetch = async (url, ...args) => {
    const hold = url.startsWith('api/bands?') && window.holdBands;
    if (hold) window.holdBands = false;
    const reply = await request(url, ...args);
    if (hold) {
      await reply.clone().json();
      await new Promise(resolve => { window.releaseBands = resolve; });
    }
    return reply;
  };
  window.plots = new WeakMap();
  for (const method of ['scale', 'fillText', 'fillRect']) {
    const draw = CanvasRenderingContext2D.prototype[method];
    CanvasRenderingContext2D.prototype[method] = function (...args) {
      if (method === 'scale') plots.set(this.canvas, {fillText: [], fillRect: []});
      plots.get(this.canvas)?.[method]?.push(args);
      return draw.apply(this, args);
    };
  }
}"""


def make_fixture(root: Path) -> Folder:
    folder = Folder(root)
    folder.make()
    carrier = generators()["carrier"]
    with closing(Catalogue(folder.catalogue)) as db:
        for centre, sources in (
            (LEFT, [(LEFT, Certainty.MEASURED), (LEFT + 500_000, Certainty.LIKELY)]),
            (RIGHT, [(RIGHT, Certainty.MEASURED), (RIGHT + 500_000, Certainty.UNKNOWN)]),
        ):
            iq = mix(
                [Placement(carrier, hz, 20) for hz, _ in sources],
                centre,
                RATE,
                0.5,
                np.random.default_rng(centre),
            )
            meta = write_scene(folder.recordings, f"fixture-{centre}", iq, centre, RATE, USABLE)
            with Reader(folder.recordings, meta) as reader:
                make_survey(reader, burst_map=False).save(survey_path(root, meta.name))
            observations = tuple(
                Observed(
                    Candidate(0, hz - 100, hz + 100, hz, 20, 20, 1, ()),
                    Named(None if certainty == Certainty.UNKNOWN else "carrier", certainty),
                    None,
                    (),
                    True,
                )
                for hz, certainty in sources
            )
            db.store(
                db.add_recording(meta, 0), Analysis("fixture", 1, 1, -90, 0, 0, (), observations)
            )
    (root / "fixture-bands.toml").write_text(
        "".join(
            f'[[band]]\nlow_hz = {low}\nhigh_hz = {high}\nname = "{name}"\n'
            for low, high, name in BANDS
        ),
        encoding="utf-8",
    )
    return folder


def drag(page: Page, start: float, end: float) -> None:
    canvas = page.locator("canvas")
    canvas.scroll_into_view_if_needed()
    box = canvas.bounding_box()
    assert box is not None
    y = box["y"] + 75
    page.mouse.move(box["x"] + start * box["width"], y)
    page.mouse.down()
    page.mouse.move(box["x"] + end * box["width"], y, steps=3)
    page.mouse.up()


def bounds(page: Page) -> tuple[str, str]:
    return tuple(page.get_by_label(f"{label} (MHz)").input_value() for label in ("From", "To"))


def exercise(page: Page, url: str) -> None:
    page.set_default_timeout(4000)
    page.add_init_script(f"({WATCH})()")
    faults: list[str] = []
    page.on("pageerror", lambda error: faults.append(str(error)))
    canvas = page.locator("canvas")
    rows = page.locator("main tbody td:first-child")
    tip = page.locator(".spectrum-tip")
    back = page.get_by_role("button", name="Back", exact=True)
    band_reply = lambda response: "/api/bands?" in response.url
    strip = lambda: canvas.evaluate("node => plots.get(node)")
    has_label = "name => document.querySelector('canvas') && plots.get(document.querySelector('canvas'))?.fillText.some(([text]) => text === name)"

    with page.expect_response(band_reply) as reply:
        page.goto(url)
    response = reply.value
    assert parse_qs(urlsplit(response.url).query) == {"low": ["19000000"], "high": ["31000000"]}
    plan = response.json()
    assert plan["country"] == "custom"
    assert [(band["low_hz"], band["high_hz"], band["name"]) for band in plan["bands"]] == BANDS
    expect(back).to_be_disabled()
    until(page, has_label, arg=SHORT)
    drawn = strip()
    labels = [(x, y) for text, x, y in drawn["fillText"] if text == SHORT]
    assert len(labels) == 2 and not any(text == LONG for text, *_ in drawn["fillText"]), drawn
    label_y = labels[0][1]
    blocks = [(x, x + w) for x, y, w, h in drawn["fillRect"] if y < label_y < y + h]
    assert len(blocks) == 3, blocks  # The second band straddles the squeezed gap.
    narrow, left, right = blocks
    assert narrow[1] < left[0] < labels[0][0] < left[1] < right[0] < labels[1][0] < right[1]
    assert 0 < right[0] - left[1] < 10, blocks
    canvas.scroll_into_view_if_needed()
    box = canvas.bounding_box()
    assert box is not None
    page.mouse.move(box["x"] + sum(narrow) / 2, box["y"] + label_y)
    expect(tip).to_contain_text(LONG)
    page.keyboard.press("Escape")
    expect(tip).to_be_hidden()
    page.mouse.move(box["x"] + (left[1] + right[0]) / 2, box["y"] + label_y)
    expect(tip).to_have_text("Not recorded")
    print("375 px: custom plan supplied both names; strip and tooltip leave the squeezed gap empty")

    page.mouse.move(0, 0)
    summary = page.get_by_text("Bands in this range", exact=True)
    summary.press("Enter")
    choice = page.get_by_role("button", name=re.compile(LONG))
    expect(choice).to_be_visible()
    expect(choice).to_contain_text("19.75")
    expect(choice).to_contain_text("20.25")
    summary.press("Tab")
    expect(choice).to_be_focused()
    choice.press("Enter")
    expect(rows).to_have_text(["20.0000"])
    assert tuple(map(float, bounds(page))) == (19.75, 20.25)
    back.press("Enter")
    expect(rows).to_have_count(4)
    until(page, has_label, arg=SHORT)

    chosen_type = page.get_by_label(re.compile(r"^Type"))
    certainty = page.get_by_label(re.compile(r"^At least"))
    kind = page.get_by_label(re.compile(r"^Show"))
    text = page.get_by_role("searchbox", name="Filter signals")
    chosen_type.select_option("carrier")
    certainty.select_option("measured")
    kind.select_option("interference")
    text.fill("measured")
    expect(rows).to_have_text(["20.0000", "30.0000"])
    with page.expect_response(
        lambda response: (
            band_reply(response)
            and int(parse_qs(urlsplit(response.url).query)["low"][0]) > 19_000_000
        )
    ):
        drag(page, 0.82, 0.20)
    first = bounds(page)
    assert 19 < float(first[0]) < 20 and 30 < float(first[1]) < 31, first
    until(page, has_label, arg=SHORT)
    page.evaluate("window.holdBands = true")
    drag(page, 0.16, 0.35)
    expect(rows).to_have_text(["20.0000"])
    until(page, "() => typeof window.releaseBands === 'function'")
    second = bounds(page)
    assert float(first[0]) < float(second[0]) < 20 < float(second[1]) < 20.25, second
    with page.expect_response(band_reply):
        back.focus()
        back.press("Enter")
    expect(rows).to_have_text(["20.0000", "30.0000"])
    expect(back).to_be_focused()
    assert bounds(page) == first
    until(page, has_label, arg=SHORT)
    restored = strip()
    page.evaluate(
        "async () => { window.releaseBands(); await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))); }"
    )
    assert strip() == restored, "Late narrow-range bands changed the restored strip"

    def fail_next_band(route) -> None:
        route.fulfill(status=503, json={"error": "fixture failure"})

    page.route("**/api/bands?*", fail_next_band, times=1)
    with page.expect_response(band_reply) as failed:
        back.press("Enter")
    assert failed.value.status == 503
    expect(back).to_be_disabled()
    expect(back).to_be_focused()
    assert bounds(page) == ("", "")
    expect(chosen_type).to_have_value("carrier")
    expect(certainty).to_have_value("measured")
    expect(kind).to_have_value("interference")
    expect(text).to_have_value("measured")
    expect(rows).to_have_text(["20.0000", "30.0000"])
    expect(canvas).to_be_visible()
    expect(page.get_by_role("alert").filter(has_text="Could not refresh")).to_have_count(0)
    assert not [rect for rect in strip()["fillRect"] if rect[1] < label_y < rect[1] + rect[3]]
    print(f"Two drags {first} then {second}; two keyboard Backs restored {first} then full range")
    print(
        "Type, kind, certainty and text survived Back; a late reply was discarded and HTTP 503 left the plot and table working"
    )

    start, end = (page.get_by_label(f"{word} (MHz)") for word in ("From", "To"))
    start.fill("19.1")
    start.press("Tab")
    with page.expect_response(
        lambda response: band_reply(response) and "high=19500000" in response.url
    ) as empty:
        end.fill("19.5")
        end.press("Tab")
    assert empty.value.json()["bands"] == []
    expect(canvas).to_be_visible()
    start.fill("500")
    start.press("Tab")
    expect(page.get_by_text("From is above To.", exact=False)).to_be_visible()
    expect(canvas).to_be_hidden()
    page.get_by_role("button", name="Show everything").click()
    expect(rows).to_have_count(4)
    expect(back).to_be_disabled()
    assert bounds(page) == ("", "")
    drag(page, 0.82, 0.20)
    expect(back).to_be_enabled()
    page.get_by_role("link", name="Unknown", exact=True).first.click()
    page.get_by_role("link", name="List every unknown signal").click()
    expect(rows).to_have_text(["30.5000"])
    expect(back).to_be_disabled()
    assert bounds(page) == ("", "") and not faults, faults
    print("Empty band list, inverted range, Show everything and all-unknown list stayed usable")


def main() -> None:
    with TemporaryDirectory() as scratch, closing(socket.socket()) as sock, sync_playwright() as pw:
        folder = make_fixture(Path(scratch))
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        app = create_app(folder, Config(bandplan="fixture-bands.toml"))
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        worker = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        try:
            with pw.chromium.launch() as browser:
                for theme in ("light", "dark"):
                    page = browser.new_page(
                        viewport={"width": 375, "height": 900}, color_scheme=theme
                    )
                    exercise(page, f"http://127.0.0.1:{sock.getsockname()[1]}/")
                    page.close()
        finally:
            server.should_exit = True
            worker.join(timeout=5)
            assert not worker.is_alive(), "Loopback server did not stop"


if __name__ == "__main__":
    main()
