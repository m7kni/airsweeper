"""Map tools with invented coordinates and no map archive or tile requests."""

import csv
import json
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import Locator, Page, expect

from airsweeper import listen_search, listen_store
from airsweeper.viewer.query import parse
from tests.viewer import data
from tools.viewer.check_search import prepare, rows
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
    # Use the real Search parser on a box that crosses the date line. The smaller
    # drawing area in the browser flows below cannot exercise that seam.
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


def _seed_tools(viewer: Viewer) -> dict[str, str]:
    old = data.Recording("tools-early", "=1+1", datetime(2025, 4, 2, tzinfo=UTC), data.TRUNKED)
    recent = data.Recording(
        "tools-late", old.receiver, datetime(2025, 4, 3, tzinfo=UTC), data.TRUNKED
    )
    for i in range(1, 6):
        rec = old if i == 1 else recent
        mode = "aprs" if i == 5 else "dmr-lrrp"
        decoded = {"source": "EX-Tool-A" if i <= 3 else "EX-Tool-B"}
        if mode == "aprs":
            decoded = {"text": "Invented map note"}
        # The highest report is the slowest, so switching measures must repaint it.
        rec.add("positions", mode, i * 120, channel=i-1, passed=True, check="example",
                latitude=i / 100, longitude=i / 100, snr_db=i * 2, decoded=decoded,
                altitude_m=i * 10, speed_kmh=6 - i)  # fmt: skip
    with TemporaryDirectory() as folder:
        for rec in (old, recent):
            path = Path(folder) / f"{rec.name}.db"
            with listen_store.run(path, {}) as (db, run):
                listen_store.insert(db, run, data.AUDIO, rec.rows, rec.source)
            listen_search.sync(viewer.pg, path)
    prepare(viewer)
    return {"receiver": old.receiver, "q": "type:dmr-lrrp,aprs"}


def _params(href: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(href).fragment.partition("?")[2])


def _tools(page: Page, viewer: Viewer, activate, *, keys: bool) -> None:
    query = _seed_tools(viewer)
    page.clock.set_fixed_time(datetime(2025, 4, 3, 12, tzinfo=UTC))
    page.goto(viewer.url + "#/map?" + urlencode(query))
    grid = page.get_by_role("region", name="Position grid", exact=False)
    dots = grid.get_by_role("button", name="Open point:", exact=False)
    expect(dots).to_have_count(5)
    form = page.get_by_role("form", name="Filter positions")
    assert form.is_visible(), "The Map does not offer inline position filters"

    def choose(node: Locator, value: str) -> None:
        if not keys:
            node.select_option(value)
            return
        viewer.tab_to(page, node)
        index = node.locator("option").evaluate_all(
            "(options, value) => options.findIndex(o => o.value === value)", value
        )
        assert index >= 0
        page.keyboard.press("Home")
        for _ in range(index):
            page.keyboard.press("ArrowDown")

    def enter(node: Locator, value: str) -> None:
        if keys:
            viewer.tab_to(page, node)
            page.keyboard.press("ControlOrMeta+A")
            if value:
                page.keyboard.insert_text(value)
            else:
                page.keyboard.press("Backspace")
        else:
            node.fill(value)

    side = page.get_by_role("complementary", name="Stations on this page")
    station_links = side.get_by_role("link")
    choose(side.get_by_label("Sort stations"), "count")
    expect(station_links.first).to_contain_text("EX-Tool-A")
    choose(side.get_by_label("Sort stations"), "latest")
    expect(station_links.first).to_contain_text("EX-Tool-B")
    enter(side.get_by_label("Find a station"), "tool-a")
    expect(station_links).to_have_count(1)
    expect(station_links.first).to_contain_text("EX-Tool-A")
    expect(dots).to_have_count(5)

    colour = page.get_by_label("Colour by")
    legend = page.get_by_role("list", name="Map colour legend")
    highest = grid.get_by_role("button", name="Open point: Unknown sender", exact=False)
    expect(highest).to_have_count(1)
    extremes = {"altitude_m": "50 m", "speed_kmh": "1 km/h"}
    marker_colours = {}
    for mode, values in (
        ("altitude_m", ["10 m", "50 m"]), ("speed_kmh", ["1 km/h", "5 km/h"]),
        ("snr_db", ["2 dB", "10 dB"]), ("age", ["0 min"]), ("protocol", ["aprs", "dmr-lrrp"]),
    ):  # fmt: skip
        choose(colour, mode)
        for value in values:
            expect(legend.get_by_text(value, exact=True)).to_be_visible()
        painted = dots.evaluate_all(
            "nodes => nodes.map(n => getComputedStyle(n, '::before').backgroundColor)"
        )
        assert len(set(painted)) >= 2, (mode, painted)
        if mode in extremes:
            swatch = legend.get_by_text(extremes[mode], exact=True).locator("i")
            marker = highest.evaluate("node => getComputedStyle(node, '::before').backgroundColor")
            expected = swatch.evaluate("node => getComputedStyle(node).backgroundColor")
            assert marker == expected, (mode, marker, expected)
            marker_colours[mode] = marker
    assert marker_colours["altitude_m"] != marker_colours["speed_kmh"], marker_colours
    choose(colour, "altitude_m")
    replay = page.get_by_role("slider", name="Replay time")
    replay.press("Home")
    expect(legend.get_by_text("50 m", exact=True)).to_have_count(0)
    expect(legend.get_by_text("10 m", exact=True)).to_be_visible()
    replay.press("End")

    search = page.get_by_role("link", name="Open in Search")
    apply = form.get_by_role("button", name="Apply filters")
    choose(form.get_by_label("Time"), "24")
    activate(apply)
    expect(dots).to_have_count(4)
    first = _params(search.get_attribute("href") or "")
    assert datetime.fromisoformat(first["from"][0]) == datetime(2025, 4, 2, 12, tzinfo=UTC)
    enter(form.get_by_label("Protocol", exact=True), "aprs")
    activate(apply)
    expect(dots).to_have_count(1)
    params = _params(search.get_attribute("href") or "")
    assert params["type"] == ["aprs"] and "q" not in params and params["from"] == first["from"]
    activate(form.get_by_role("button", name="Clear protocol"))
    expect(dots).to_have_count(4)
    enter(form.get_by_label("Frequency (MHz)"), "450.025")
    activate(apply)
    expect(dots).to_have_count(1)
    expect(dots.first).to_contain_text("EX-Tool-A")
    assert _params(search.get_attribute("href") or "")["freq"] == ["450025000"]
    activate(form.get_by_role("button", name="Clear frequency"))
    expect(dots).to_have_count(4)
    choose(form.get_by_label("Time"), "all")
    activate(apply)
    expect(dots).to_have_count(5)

    def pick_area(name: str) -> None:
        activate(page.get_by_role("button", name=name))
        expect(grid).to_be_focused()
        if keys:
            if name == "Draw box":
                for arrow in ("Shift+ArrowLeft", "Shift+ArrowDown", "Enter", "Shift+ArrowRight", "Shift+ArrowRight",
                              "Shift+ArrowUp", "Shift+ArrowUp", "Enter"):  # fmt: skip
                    page.keyboard.press(arrow)
            else:
                for arrow in ("Enter", "Shift+ArrowRight", "Enter"):
                    page.keyboard.press(arrow)
        else:
            grid.scroll_into_view_if_needed()
            middle = dots.nth(2).bounding_box()
            assert middle
            x, y = middle["x"] + middle["width"] / 2, middle["y"] + middle["height"] / 2
            dx = -20 if name == "Draw box" else 0
            page.mouse.move(x + dx, y - dx)
            page.mouse.down()
            page.mouse.move(x + 20, y - 20, steps=4)
            page.mouse.up()
        expect(dots).to_have_count(1)
        expect(dots.first).to_contain_text("EX-Tool-A")

    pick_area("Draw box")
    current = _params(page.url)
    linked = _params(search.get_attribute("href") or "")
    assert current == linked and current["receiver"] == [query["receiver"]]
    box, _ = parse(current["q"][0], "UTC")
    assert box.bbox is not None and box.near is None
    west, south, east, north = box.bbox
    assert 0.02 < west < 0.03 < east < 0.04 and 0.02 < south < 0.03 < north < 0.04
    activate(search)
    expect(rows(page)).to_have_count(1)
    expect(rows(page).first).to_contain_text("EX-Tool-A")
    page.go_back()
    clear = form.get_by_role("button", name="Clear area")
    activate(clear)
    expect(dots).to_have_count(5)
    pick_area("Draw radius")
    linked = _params(search.get_attribute("href") or "")
    around, _ = parse(linked["q"][0], "UTC")
    assert around.bbox is None and around.near is not None
    lat, lon, km = around.near
    assert abs(lat - 0.03) < 0.001 and abs(lon - 0.03) < 0.001 and 0.05 < km < 1
    activate(clear)
    expect(dots).to_have_count(5)

    activate(page.get_by_role("link", name="List", exact=True))
    table = page.get_by_role("table", name="Position reports")
    shown = table.locator("tbody tr")
    expect(shown).to_have_count(5)
    newest, oldest = shown.first, shown.last
    for value in ("450.050 MHz", "10 dB", query["receiver"]):
        expect(newest.get_by_role("cell", name=value, exact=True)).to_be_visible()
    csv_button = page.get_by_role("button", name="CSV", exact=True)
    expect(csv_button).to_be_disabled()
    for row in (newest, oldest):
        activate(row.get_by_role("checkbox"))
    expect(page.get_by_role("status").filter(has_text="2 selected")).to_be_visible()
    with page.expect_download() as saved:
        activate(csv_button)
    exported = list(csv.DictReader(saved.value.path().read_text().splitlines()))
    assert {float(row["latitude"]) for row in exported} == {0.01, 0.05}
    assert {row["receiver"] for row in exported} == {"'=1+1"}
    with page.expect_download() as saved:
        activate(page.get_by_role("button", name="GeoJSON", exact=True))
    features = json.loads(saved.value.path().read_text())["features"]
    assert {tuple(feature["geometry"]["coordinates"][:2]) for feature in features} == {
        (0.01, 0.01),
        (0.05, 0.05),
    }
    assert all("receiver" not in feature["properties"] for feature in features)


def check(page: Page, viewer: Viewer) -> None:
    def click(node: Locator) -> None:
        node.click()

    _overlay(page, viewer, click)
    _contracts(page)
    _tools(page, viewer, click, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    def activate(node: Locator) -> None:
        viewer.tab_to(page, node)
        page.keyboard.press("Space" if node.get_attribute("type") == "checkbox" else "Enter")

    _overlay(page, viewer, activate)
    _tools(page, viewer, activate, keys=True)
