"""Drive the real page and parse its downloaded CSV using generated loopback data."""

from __future__ import annotations

import csv
import json
import socket
import threading
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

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

CENTRE = 200_000_000
RATE = 3_000_000
BANDS = {
    0: '=1+1, "[match] <b>invented</b>"\nsecond line',
    50: "+2 [match]",
    100: "-3 [match]",
    150: "@fixture [match]",
    200: " \t=4 [match]",
}
FREQUENCIES = ["200.0000", "200.2500", "200.5000", "200.7500", "201.0000"]

# Keep the real clock and HTTP data, but trigger polling and release one HTTP reply on demand.
CLOCK = """() => {
  const schedule = window.setTimeout.bind(window), request = window.fetch.bind(window);
  window.setTimeout = (fn, delay, ...args) => {
    if (delay === 5000) { window.nextPulse = fn; return; }
    return schedule(fn, delay, ...args);
  };
  window.fetch = async (url, ...args) => {
    const reply = request(url, ...args);
    if (url.split('?')[0] === window.holdReply) {
      window.holdReply = null;
      await new Promise(resolve => { window.releaseReply = resolve; });
    }
    return reply;
  };
}"""


def make_fixture(root: Path) -> Folder:
    folder = Folder(root)
    folder.make()
    carrier = generators()["carrier"]
    offsets = range(201)
    hz = lambda i: CENTRE + i * 5000
    strength = lambda i: 20 + i // 50 if i in BANDS else 10
    placements = [Placement(carrier, hz(i), strength(i)) for i in BANDS]
    iq = mix(placements, CENTRE, RATE, 1.0, np.random.default_rng(11))
    meta = write_scene(folder.recordings, "invented-list", iq, CENTRE, RATE)
    spare = write_scene(folder.recordings, "invented-spare", iq, CENTRE, RATE, radio="spare")
    with Reader(folder.recordings, meta) as reader:
        make_survey(reader, burst_map=False).save(survey_path(root, meta.name))
    # Declare the catalogue results independently of detection to exercise the page cut-off.
    observations = tuple(
        Observed(
            Candidate(0, hz(i) - 100, hz(i) + 100, hz(i), strength(i), strength(i), 1, ()),
            Named(None, Certainty.UNKNOWN),
            None,
            (),
            True,
        )
        for i in offsets
    )
    with closing(Catalogue(folder.catalogue)) as catalogue:
        catalogue.store(
            catalogue.add_recording(meta, 0), Analysis("fixture", 1, 1, -90, 0, 0, (), observations)
        )
        catalogue.add_recording(spare, 0)
    # Send the exact edge cases through the real band plan, query, JSON and page.
    (root / "fixture-bands.toml").write_text(
        "".join(
            f"[[band]]\nlow_hz = {hz(i) - 100}\nhigh_hz = {hz(i) + 100}\nname = {json.dumps(name)}\n"
            for i, name in BANDS.items()
        ),
        encoding="utf-8",
    )
    return folder


@contextmanager
def serve(folder: Folder) -> Iterator[str]:
    app = create_app(folder, Config(bandplan="fixture-bands.toml"))
    with closing(socket.socket()) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        worker = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{listener.getsockname()[1]}/"
        finally:
            server.should_exit = True
            worker.join(timeout=5)
            assert not worker.is_alive(), "Loopback server did not stop"


def check_signals(page: Page, url: str, folder: Folder) -> None:
    page.add_init_script(f"({CLOCK})()")
    page.goto(url)
    field = page.get_by_role("searchbox", name="Filter signals")
    download = page.get_by_role("button", name="Download CSV")
    rows = page.locator("main tbody tr:visible")
    frequencies = rows.locator("td:first-child")
    expect(rows).to_have_count(200)
    expect(page.get_by_text("the first 200 are loaded", exact=False)).to_be_visible()
    expect(
        page.get_by_role("img", name="Spectrum. Use the table below to filter the signals by text.")
    ).to_be_visible()
    until(page, "() => typeof window.nextPulse === 'function'")
    queries = []
    page.on(
        "request",
        lambda request: queries.append(request.url) if "/api/signals?" in request.url else None,
    )
    field.fill("[MaTcH]")
    expect(frequencies).to_have_text(FREQUENCIES[:-1])
    assert not queries, "Typing sent a signals request"
    expect(rows.first.locator("td:nth-child(7)")).to_have_js_property("textContent", BANDS[0])
    expect(rows.locator("b")).to_have_count(0)

    # Show more must keep its original pagination, and the response must use the latest edit.
    page.evaluate("window.holdReply = 'api/signals'")
    page.get_by_role("button", name="Show more").click()
    until(page, "() => typeof window.releaseReply === 'function'")
    field.fill("  [mAtch]  ")
    page.evaluate("window.releaseReply(); window.releaseReply = null")
    expect(frequencies).to_have_text(FREQUENCIES)
    assert len(queries) == 1 and "limit=800" in queries[0] and "text=" not in queries[0]
    expect(field).to_be_focused()
    expect(field).to_have_value("  [mAtch]  ")
    page.get_by_role("button", name="Strength (dB)").click()
    expect(frequencies).to_have_text(list(reversed(FREQUENCIES)))
    expect(page.get_by_role("columnheader", name="Strength (dB)")).to_have_attribute(
        "aria-sort", "descending"
    )
    with page.expect_download() as received:
        download.click()
    result = received.value
    assert result.suggested_filename == "signals.csv"
    with result.path().open(encoding="utf-8", newline="") as stream:
        parsed = list(csv.reader(stream, strict=True))
    assert parsed == [
        [
            "Frequency (MHz)",
            "Name",
            "Certainty",
            "Width",
            "Strength (dB)",
            "Heard",
            "Band",
            "Also heard as",
        ],
        *(
            [FREQUENCIES[i], "Unknown", "unknown", "200 Hz", str(20 + i), "1x", "'" + band, ""]
            for i, band in reversed(list(enumerate(BANDS.values())))
        ),
    ]
    print("Chromium downloaded the exact header and five sorted, escaped, formula-safe rows")

    # Change generated results, then focus the filter after the poll starts but before it can render.
    with closing(Catalogue(folder.catalogue)) as catalogue, catalogue.transaction():
        catalogue.db.execute(
            "UPDATE recording SET state='failed', error='[Fixture] not examined' WHERE name='invented-spare'"
        )
        catalogue.db.execute("UPDATE signal SET best_snr_db=99 WHERE centre_hz=?", (CENTRE,))
    page.evaluate("() => { document.activeElement.blur(); scrollTo(0, 0); }")
    # Scrolling back can put the chart under the pointer. Hover pauses polling.
    page.mouse.move(0, 0)
    page.evaluate("() => { window.holdReply = 'api/slices'; window.poll = window.nextPulse(); }")
    until(page, "() => typeof window.releaseReply === 'function'")
    field.evaluate("node => { window.activeFilter = node; node.focus({preventScroll: true}); }")
    page.evaluate(
        "async () => { window.releaseReply(); window.releaseReply = null; await window.poll; }"
    )
    expect(field).to_be_focused()
    assert field.evaluate("node => node === window.activeFilter")
    expect(frequencies).to_have_text(list(reversed(FREQUENCIES)))
    page.evaluate(
        "() => { document.activeElement.blur(); scrollTo(0, 0); return window.nextPulse(); }"
    )
    expect(frequencies).to_have_text([FREQUENCIES[0], *reversed(FREQUENCIES[1:])])
    expect(field).to_have_value("  [mAtch]  ")
    field.fill("not a band")
    expect(rows).to_have_count(0)
    expect(download).to_be_disabled()
    field.fill("")
    expect(rows).to_have_count(201)
    expect(download).to_be_enabled()
    print(
        "Chromium preserved filter focus in flight, restored sort on idle refresh and cleared to all loaded rows"
    )


def check_other_tables(page: Page) -> None:
    page.get_by_role("link", name="Recordings", exact=True).click()
    field = page.get_by_role("searchbox", name="Filter recordings")
    rows = page.locator("main tbody tr:visible")
    expect(rows).to_have_count(2)
    field.fill("[fixture]")
    expect(rows).to_have_count(1)
    expect(rows.first.locator("td:nth-child(3)")).to_have_text("spare")
    field.fill("")
    expect(rows).to_have_count(2)

    page.get_by_role("link", name="What it knows").click()
    field = page.get_by_role("searchbox", name="Filter types")
    expect(field).to_be_visible()
    tables = page.locator("main table")
    recognised = tables.nth(0).locator("tbody tr:visible")
    not_yet = tables.nth(1).locator("tbody tr:visible")
    original = (recognised.all_text_contents(), not_yet.all_text_contents())
    assert all(original)
    field.fill("CANNOT BE RECOGNISED YET")
    expect(recognised).to_have_count(0)
    assert not_yet.all_text_contents() == original[1]
    field.fill("GENERATED SIGNALS")
    assert 0 < recognised.count() <= len(original[0])
    expect(not_yet).to_have_count(0)
    field.fill("")
    assert (recognised.all_text_contents(), not_yet.all_text_contents()) == original
    print("Chromium filtered Recordings and both Types tables and restored their original rows")


def main() -> None:
    with TemporaryDirectory() as scratch, sync_playwright() as playwright:
        folder = make_fixture(Path(scratch))
        with playwright.chromium.launch() as browser, serve(folder) as url:
            page = browser.new_page()
            page.set_default_timeout(3500)
            check_signals(page, url, folder)
            check_other_tables(page)


if __name__ == "__main__":
    main()
