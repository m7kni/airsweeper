"""Map tools with invented coordinates and no map archive or tile requests."""

import csv
import json
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlencode

from playwright.sync_api import Locator, Page, expect

from airsweeper import listen_search, listen_store
from airsweeper.viewer.query import parse
from tests.viewer import data
from tools.viewer.check_search import prepare
from tools.viewer.run import Viewer


def _start(page: Page, viewer: Viewer) -> Locator:
    rec = data.Recording(
        "map-tools", "EX-Draw-Radio", datetime(2025, 4, 1, tzinfo=UTC), data.TRUNKED
    )
    for i in range(1, 4):
        rec.add("positions", "dmr-lrrp", i, passed=True, check="example",
                latitude=i / 100, longitude=i / 100,
                decoded={"source": "EX-Draw-A", "altitude_m": 10 * i, "speed_kmh": i})  # fmt: skip
    with TemporaryDirectory() as folder:
        path = Path(folder) / "map-tools.db"
        with listen_store.run(path, {}) as (db, run):
            listen_store.insert(db, run, data.AUDIO, rec.rows, rec.source)
        listen_search.sync(viewer.pg, path)
    prepare(viewer)
    query = urlencode({"from": "2025-04-01T00:00:00Z", "to": "2025-04-02T00:00:00Z"})
    page.goto(viewer.url + "#/map?" + query)
    grid = page.get_by_role("region", name="Position grid", exact=False)
    expect(grid.get_by_role("button", name="Open point:", exact=False)).to_have_count(3)
    return grid


def _overlay(page: Page, viewer: Viewer, activate) -> None:
    grid = _start(page, viewer)
    controls = page.get_by_text("Reception and terrain", exact=True)
    upload = page.get_by_label("Local horizon or receivers")
    remember = page.get_by_role("checkbox", name="Remember overlay in this browser")
    outline = grid.locator(".map-horizon")

    activate(controls)
    upload.set_input_files({
        "name": "invented.geojson",
        "mimeType": "application/geo+json",
        "buffer": json.dumps({
            "type": "LineString", "coordinates": [[0.01, 0.01], [0.02, 0.02]],
        }).encode(),
    })  # fmt: skip
    expect(outline).to_have_count(1)
    assert remember.is_visible(), "The Map offers no opt-in to remember a local overlay"
    expect(remember).not_to_be_checked()
    page.reload()
    activate(controls)
    expect(outline).to_have_count(0)
    upload.set_input_files({
        "name": "invented.geojson",
        "mimeType": "application/geo+json",
        "buffer": json.dumps({"type": "Feature", "properties": {"note": "Not geometry"},
            "geometry": {"type": "LineString", "coordinates": [[0.01, 0.01], [0.02, 0.02]]},
        }).encode(),
    })  # fmt: skip
    expect(outline).to_have_count(1)
    activate(remember)
    expect(remember).to_be_checked()
    assert not page.evaluate(
        "() => Object.values(localStorage).some(v => v.includes('Not geometry'))"
    )
    upload.set_input_files(
        {"name": "invalid.geojson", "mimeType": "application/json", "buffer": b"{}"}
    )
    expect(page.get_by_text("Choose GeoJSON lines", exact=False)).to_be_visible()
    expect(outline).to_have_count(1)
    page.reload()
    activate(controls)
    expect(outline).to_have_count(1)
    expect(remember).to_be_checked()
    expect(page.get_by_label("Round receiver")).to_be_checked()
    activate(page.get_by_role("button", name="Clear overlay"))
    expect(outline).to_have_count(0)
    page.reload()
    activate(controls)
    expect(remember).not_to_be_checked()
    expect(outline).to_have_count(0)


def _contracts(page: Page) -> None:
    # These modules are handed off to the Map screen separately. Pin the browser-to-Search
    # contract with the real parser, rather than treating recognition of the link as proof.
    original = 'text:"keep near:1,2,3" bbox:0,0,1,1'
    _, read = parse(original, "UTC")
    box, nearby, limits, exported = page.evaluate(
        """async ({original, read}) => {
          const {areaTerm} = await import('/screens/map/draw.js');
          const {areaFilters} = await import('/screens/map/filters.js');
          const {colourRange} = await import('/screens/map/colours.js');
          const {positionsCsv} = await import('/screens/map/layers.js');
          const filters = {q: [original]};
          const box = areaTerm('bbox', [180.125, 0.75], [179.875, -0.5]);
          const near = areaTerm('near', [0, 0], [0.01, 0]);
          const limits = colourRange([...Array.from({length: 19}, (_, i) => i), 9999]);
          const csv = positionsCsv([{frequency: 'ignored', freq_hz: 123450000, snr_db: -2.5,
            receiver: '=1+1', station: {name: 'Not for CSV'}}]);
          return [areaFilters(filters, read, box).q, areaFilters(filters, read, near).q, limits, csv];
        }""",
        {"original": original, "read": read},
    )
    boxed, _ = parse(box, "UTC")
    assert boxed.bbox == (179.875, -0.5, -179.875, 0.75)
    around, _ = parse(nearby, "UTC")
    assert around.bbox is None and around.near is not None
    lat, lon, km = around.near
    assert lat == lon == 0 and 1.10 < km < 1.12
    assert boxed.words == around.words and boxed.words[0].text == "keep near:1,2,3"
    assert limits[0] <= 2 and 16 <= limits[1] <= 18
    [row] = csv.DictReader(exported.splitlines())
    assert row["freq_hz"] == "123450000" and row["snr_db"] == "-2.5"
    assert row["receiver"] == "'=1+1" and "Not for CSV" not in exported


def check(page: Page, viewer: Viewer) -> None:
    _overlay(page, viewer, lambda node: node.click())
    _contracts(page)


def keyboard(page: Page, viewer: Viewer) -> None:
    def activate(node: Locator) -> None:
        viewer.tab_to(page, node)
        page.keyboard.press("Space" if node.get_attribute("type") == "checkbox" else "Enter")

    _overlay(page, viewer, activate)
