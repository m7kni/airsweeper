"""Map and List against the real API. The runner fails on any request to another site."""

import gzip
import json
import math
import re
import struct
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import Locator, Page, expect

from airsweeper import listen_search, listen_store
from tests.viewer import data
from tests.viewer.data import position_attribution as owners
from tests.viewer.data import positions as made
from tools.viewer import check_shortcuts
from tools.viewer.check_player import until
from tools.viewer.check_search import prepare, rows
from tools.viewer.run import Viewer

_FILTERS = {
    "q": f"type:{made.MODE}", "has": "position", "from": made.START,
    "to": made.END, "receiver": made.RECEIVER,
}  # fmt: skip


def _archive(*, whole_level: bool = False) -> bytes:
    # One MVT earth polygon, a rectangle from (0, 0) to (932, 4096). Its east edge
    # runs through the second unknown sender in the position fixture, to within a pixel.
    tile = gzip.compress(
        bytes.fromhex(
            "1a 1d 78 02 0a 05 65 61 72 74 68 12 12 18 03 22 0e "
            "09 00 00 1a c8 0e 00 00 80 40 c7 0e 00 0f"
        )
    )
    # One directory entry for z14, column 8192, row 8191, with one copy at offset zero.
    # For cache pressure, repeat the polygon across all 256 tiles at z4, starting at ID 85.
    entry = "01 55 80 02" if whole_level else "01 aa d5 aa 95 01 01"
    zoom = 4 if whole_level else 14
    root = gzip.compress(bytes.fromhex(entry) + bytes([len(tile), 1]))
    meta = gzip.compress(b'{"vector_layers":[{"id":"earth","fields":{}}]}')
    header = bytearray(127)
    start = len(header) + len(root)
    header[:8] = b"PMTiles\x03"
    struct.pack_into("<4Q", header, 8, len(header), len(root), start, len(meta))
    struct.pack_into("<4Q", header, 40, start + len(meta), 0, start + len(meta), len(tile))
    struct.pack_into("<3Q", header, 72, 256 if whole_level else 1, 1, 1)
    header[96:102] = bytes([1, 2, 2, 1, zoom, zoom])  # clustered, gzip twice, MVT, zoom range
    struct.pack_into("<iiB", header, 110, 220000, 220000, zoom)
    return bytes(header) + root + meta + tile


_map_file: Path


def viewer_settings(folder: Path, pg) -> str:
    global _map_file
    _map_file = folder / "invented.pmtiles"
    _map_file.write_bytes(_archive())
    return "map_file = 'invented.pmtiles'\n"


def _start(page: Page, viewer: Viewer) -> Locator:
    with TemporaryDirectory() as folder:
        made.load(viewer.pg, Path(folder))
        owners.load(viewer.pg, Path(folder))
        viewer.pg.execute(
            "UPDATE radio.position SET course_deg=90, speed_kmh=300 WHERE course_deg=0"
        )
        viewer.pg.execute("""UPDATE radio.event SET fields=fields||'{"accuracy_m":23}',snr_db=17
            WHERE id IN (SELECT event_id FROM radio.position WHERE course_deg=90)""")
        # Two pairs at opposite ends of a diagonal, plus one close neighbour.
        near = data.Recording("near", made.RECEIVER, datetime(2025, 2, 1, tzinfo=UTC), data.TRUNKED)
        for second, offset in enumerate((0, 0, 5, 100, 100), 1):
            near.add(
                "positions",
                made.MODE,
                second,
                passed=True,
                check="example",
                latitude=offset / 10000,
                longitude=offset / 10000,
            )
        path = Path(folder) / "near.db"
        with listen_store.run(path, {}) as (db, run):
            listen_store.insert(db, run, data.AUDIO, near.rows, near.source)
        listen_search.sync(viewer.pg, path)
        dense = data.Recording(
            "dense", made.RECEIVER, datetime(2025, 3, 1, tzinfo=UTC), data.TRUNKED
        )
        for second in range(120):
            dense.add(
                "positions",
                made.MODE,
                second,
                passed=True,
                check="example",
                decoded={"source": made.A},
                latitude=second / 10000,
                longitude=second / 10000,
            )
        path = Path(folder) / "dense.db"
        with listen_store.run(path, {}) as (db, run):
            listen_store.insert(db, run, data.AUDIO, dense.rows, dense.source)
        listen_search.sync(viewer.pg, path)
    prepare(viewer)
    page.goto(viewer.url + "#/search?" + urlencode(_FILTERS))
    expect(rows(page)).to_have_count(7)
    return page.get_by_role("button", name="Map", exact=True)


def _kept(page: Page) -> None:
    parts = parse_qs(urlsplit(page.url).fragment.partition("?")[2])
    assert all(parts[k] == [v] for k, v in _FILTERS.items()), parts


def _dated_identity(link: Locator) -> None:
    params = parse_qs((link.get_attribute("href") or "").partition("?")[2])
    assert params["from"] == [made.START] and params["to"] == [made.END], params


def _open(page: Page, run, opener: Locator, viewer: Viewer) -> None:
    with page.expect_response(
        lambda r: r.ok and re.fullmatch(r"/api/v1/items/[0-9a-f]{64}", urlsplit(r.url).path)
    ) as found:
        run(opener)
    item = found.value.json()
    assert item["recording"] in {
        uid.hex
        for (uid,) in viewer.pg.execute(
            "SELECT uid FROM recording WHERE radio=%s", (made.RECEIVER,)
        )
    }
    parts = parse_qs(urlsplit(page.url).fragment.partition("?")[2])
    assert parts["item"] == [item["key"]] and parts["rec"] == [item["recording"]]
    expect(page.get_by_role("complementary", name="Details")).to_be_visible()


def _centre(node: Locator) -> tuple[float, float]:
    box = node.bounding_box()
    assert box
    return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2


def _on_grid(node: Locator, grid: Locator) -> tuple[float, float]:
    """Camera position should not depend on the page scroll from reaching a control."""
    x, y = _centre(node)
    left, top = _centre(grid)
    return x - left, y - top


def _theme(page: Page, grid: Locator, coast: Locator, viewer: Viewer) -> None:
    # The land itself changes colour, not a filter over the finished canvas.
    before = _centre(coast)
    canvas = grid.locator(".maplibregl-canvas").element_handle(timeout=5000)
    opposite = "light" if viewer.theme == "dark" else "dark"
    for step, theme in enumerate((viewer.theme, opposite, viewer.theme)):
        if step:
            page.get_by_role("button", name=f"Use the {theme} theme").click()
        until(
            page,
            """([canvas, point, dark]) => {
                const x = Math.round(point - canvas.getBoundingClientRect().left) - 4;
                const ctx = document.createElement('canvas').getContext('2d');
                ctx.drawImage(canvas, -x, -canvas.height/2);
                const [r,g,b,a] = ctx.getImageData(0, 0, 1, 1).data;
                return a === 255 && (r + g + b < 3 * 128) === dark;
            }""",
            arg=[canvas, before[0], theme == "dark"],
        )
        assert math.dist(before, _centre(coast)) < 1


def _move(page: Page, grid: Locator, unknown: Locator) -> None:
    grid.scroll_into_view_if_needed()
    anchor, coast = unknown.first, unknown.last
    before = _centre(coast)
    original = _on_grid(coast, grid)
    fixed = _centre(anchor)

    def aligned() -> None:
        # Sample the land and sea either side of the point, independently of the drawn markers.
        until(
            page,
            """([grid, point]) => {
                const ctx = document.createElement('canvas').getContext('2d');
                for (const canvas of grid.querySelectorAll('canvas')) {
                    const x = Math.round(point - canvas.getBoundingClientRect().left);
                    ctx.drawImage(canvas, 4 - x, -canvas.height / 2);
                }
                const sample = x => ctx.getImageData(x, 0, 1, 1).data;
                const land = sample(0), sea = sample(8);
                return land[3] === 255 && sea[3] === 255 && land.slice(0,3).some((v,i) => v !== sea[i]);
            }""",
            arg=[grid.element_handle(), _centre(coast)[0]],
        )

    aligned()
    page.mouse.move(*fixed)
    page.mouse.wheel(0, -120)
    until(
        page,
        "([node, x]) => node.getBoundingClientRect().right < x",
        arg=[coast.element_handle(), before[0]],
    )
    assert abs(_centre(coast)[0] - fixed[0]) > 1.2 * abs(before[0] - fixed[0])
    assert math.dist(_centre(anchor), fixed) < 1
    aligned()

    left, top = _centre(grid)
    page.mouse.move(left - 150, top)
    page.mouse.down()
    page.mouse.move(left - 90, top - 30, steps=4)
    page.mouse.up()
    until(
        page,
        "([node, x]) => node.getBoundingClientRect().left > x + 40",
        arg=[anchor.element_handle(), fixed[0]],
    )
    assert math.dist(_centre(anchor), (fixed[0] + 60, fixed[1] - 30)) < 1
    aligned()
    page.get_by_role("button", name="Fit points").click()
    until(
        page,
        "([node, x]) => node.getBoundingClientRect().left < x",
        arg=[coast.element_handle(), before[0]],
    )
    fitted = _on_grid(coast, grid)
    assert math.dist(fitted, original) < 1, (fitted, original)
    aligned()


def _crowded(page: Page, viewer: Viewer, activate, keyboard: bool) -> None:
    query = urlencode({**_FILTERS, "from": "2025-02-01T00:00:00Z", "to": "2025-02-02T00:00:00Z"})
    with page.expect_response(lambda r: urlsplit(r.url).path == "/api/v1/positions") as reply:
        page.goto(viewer.url + "#/map?" + query)
    points = reply.value.json()["points"]
    assert len(points) == 5
    grid = page.get_by_role("region", name=re.compile("^Position grid"))
    pins = grid.get_by_role("button")
    three = grid.get_by_role("button", name="Show 3 nearby reports")
    pair = grid.get_by_role("button", name="Show 2 nearby reports")
    expect(pins).to_have_count(2)
    expect(three).to_have_text("3")
    expect(pair).to_have_text("2")
    if keyboard:
        viewer.tab_to(page, grid)
        page.keyboard.press("=")
    else:
        for width in (1500, 1724):
            page.set_viewport_size({"width": width, "height": 900})
            # Measure both points in the same frame, after the resize observer has run.
            a, b = pins.evaluate_all("""nodes => new Promise(done =>
                requestAnimationFrame(() => requestAnimationFrame(() =>
                    done(nodes.map(n => n.getBoundingClientRect().toJSON())))))""")
            assert abs(abs(b["x"] - a["x"]) - abs(b["y"] - a["y"])) < 1, (a, b)
        page.get_by_role("button", name="Zoom in").click()
    # The neighbour splits away, while the coincident reports can still be reached.
    expect(grid.get_by_role("button", name=re.compile("^Open point:"))).to_be_in_viewport()
    expect(pair).to_be_in_viewport()
    activate(page.get_by_role("button", name="Fit points"))
    expect(three).to_be_in_viewport()
    activate(three)
    box = page.get_by_role("dialog", name="3 nearby reports")
    packets = box.get_by_role("listitem")
    expect(packets).to_have_count(3)
    page.keyboard.press("Escape")
    expect(three).to_be_focused()
    activate(three)
    _open(page, activate, packets.last.get_by_role("button"), viewer)
    assert parse_qs(urlsplit(page.url).fragment.partition("?")[2])["item"] == [points[-1]["key"]]
    expect(box).not_to_be_visible()
    page.keyboard.press("Escape")
    expect(three).to_be_focused()


def _layers(page: Page, grid: Locator) -> None:
    page.get_by_text("Reception and terrain", exact=True).click()
    file = page.get_by_label("Local horizon or receivers")
    file.set_input_files({"name": "bad.geojson", "mimeType": "application/json", "buffer": b"{}"})
    expect(page.get_by_text(re.compile("Choose GeoJSON lines"))).to_be_visible()
    data = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {"receiver": made.RECEIVER},
                "geometry": {"type": "Point", "coordinates": [5 / 1000, 6 / 1000]},
            },
            {
                "type": "Feature",
                "properties": {},
                "geometry": {
                    "type": "LineString",
                    "coordinates": [[3 / 1000, 4 / 1000], [4 / 1000, 5 / 1000]],
                },
            },
        ],
    }
    file.set_input_files(
        {
            "name": "made.geojson",
            "mimeType": "application/json",
            "buffer": json.dumps(data).encode(),
        }
    )
    expect(grid.locator("rect")).to_have_count(1)
    expect(grid.locator("polyline")).to_have_count(1)
    page.get_by_label("Horizon", exact=True).uncheck()
    expect(grid.locator("polyline")).to_have_count(0)
    page.get_by_label("Reception density").check()
    expect(grid.locator("circle")).to_have_count(7)
    page.get_by_label("Reception density").uncheck()
    expect(grid.locator("circle")).to_have_count(0)
    page.get_by_label("Receiver links").check()
    point = grid.get_by_role("button", name=re.compile(f"^Open point: {made.A}")).last
    expect(point).to_have_attribute("data-tip", re.compile("SNR 17 dB"))
    point.hover()
    hop = grid.locator("polyline")
    expect(hop).to_have_count(1)
    expect(grid.locator("svg text")).to_have_text("17 dB")
    coarse = hop.get_attribute("points")
    page.get_by_label("Round receiver").uncheck()
    expect(hop).to_have_count(0)
    point.hover()
    expect(hop).to_have_count(1)
    assert hop.get_attribute("points") != coarse
    page.get_by_role("slider", name="Replay time").press("Home")
    expect(grid.get_by_role("button")).to_have_count(1)
    for kind in ("GeoJSON", "KML", "GPX"):
        with page.expect_download() as saved:
            page.get_by_role("button", name=kind, exact=True).click()
        content = saved.value.path().read_bytes()
        if kind == "GeoJSON":
            [fix] = json.loads(content)["features"]
            assert fix["properties"]["accuracy_m"] == 23
        else:
            node = "Placemark" if kind == "KML" else "wpt"
            assert len(ET.fromstring(content).findall(".//{*}" + node)) == 1
    page.get_by_role("slider", name="Replay time").press("End")
    page.get_by_text("Reception and terrain", exact=True).click()


def _shortcuts(page: Page, grid: Locator, point: Locator) -> None:
    def enable(value: bool) -> None:
        check_shortcuts.help_button(page).click()
        check_shortcuts.option(page).set_checked(value)
        check_shortcuts.close_help(page)

    enable(False)
    # Focused navigation still works. Leave the map off centre so a reset is visible.
    fitted = point.evaluate("node => node.style.left")
    grid.press("ArrowRight")
    until(page, "([n, x]) => n.style.left !== x", arg=[point.element_handle(), fitted])
    moved = point.evaluate("node => node.style.left")
    point.focus()
    check_shortcuts.press(page, "t", "l", "h")
    expect(page.get_by_role("button", name="Tracks (T)")).to_have_attribute("aria-pressed", "true")
    expect(page.get_by_role("button", name="Labels (L)")).to_have_attribute("aria-pressed", "true")
    assert point.evaluate("node => node.style.left") == moved
    page.keyboard.press("i")
    expect(page.get_by_label("Station on this page")).to_have_value("")
    expect(point).to_be_focused()

    enable(True)
    search = page.get_by_role("combobox", name="Search everything")
    query = search.input_value()
    search.fill("")
    check_shortcuts.press(page, "t", "l", "h", "i")
    expect(search).to_have_value("tlhi")
    search.fill(query)
    assert point.evaluate("node => node.style.left") == moved
    grid.press("h")
    until(page, "([n, x]) => n.style.left === x", arg=[point.element_handle(), fitted])


def _playback(page: Page, grid: Locator) -> None:
    east = grid.get_by_role("button", name=re.compile(f"^Open point: {made.A}")).last
    expect(east).to_have_attribute("data-tip", re.compile("0 m.*300 km/h.*90 °"))
    assert (
        east.locator("i").evaluate("node => new DOMMatrix(getComputedStyle(node).transform).b") == 1
    )
    colour = page.get_by_label("Colour by")
    legend = page.get_by_role("list", name="Map colour legend")
    colour.select_option("altitude_m")
    expect(legend.get_by_text("0 m", exact=True)).to_be_visible()
    colour.select_option("speed_kmh")
    expect(legend.get_by_text("300 km/h", exact=True)).to_be_visible()
    _shortcuts(page, grid, east)
    grid.focus()
    page.keyboard.press("t")
    expect(grid.locator("svg line")).to_have_count(0)
    page.keyboard.press("t")
    expect(grid.locator("svg line")).to_have_count(2)
    page.keyboard.press("l")
    expect(grid.locator("button span:visible")).to_have_count(0)
    page.keyboard.press("l")
    expect(grid.locator("button span:visible")).to_have_count(2)
    east.focus()
    page.keyboard.press("i")
    station = page.get_by_label("Station on this page")
    expect(station).to_have_value(f"dmr-radio::{made.A}")
    expect(page.get_by_role("slider", name=re.compile("^SNR"))).to_have_attribute(
        "aria-valuetext", re.compile("17 dB")
    )
    expect(page.get_by_role("slider", name=re.compile("^Height"))).to_have_attribute(
        "aria-valuetext", re.compile("0 m")
    )
    grid.focus()
    page.keyboard.press("i")
    expect(station).to_have_value("")
    slider = page.get_by_role("slider", name="Replay time")
    slider.press("Home")
    expect(grid.get_by_role("button")).to_have_count(1)
    assert parse_qs(urlsplit(page.url).fragment.partition("?")[2])["replay"][0].startswith(
        "2025-01-01"
    )
    page.reload()
    expect(grid.get_by_role("button")).to_have_count(1)
    page.get_by_role("button", name="Play", exact=True).click()
    page.get_by_role("button", name="Pause", exact=True).click()
    page.get_by_label("Replay speed").select_option("8")
    page.get_by_role("button", name="Play", exact=True).click()
    expect(grid.get_by_role("button")).to_have_count(7)
    assert "replay=" not in page.url
    _kept(page)


def _before_first(page: Page, viewer: Viewer, grid: Locator) -> None:
    slider = page.get_by_role("slider", name="Replay time")
    slider.press("Home")
    cutoff = parse_qs(urlsplit(page.url).fragment.partition("?")[2])["replay"][0]
    station = f"dmr-radio::{made.B}"
    page.get_by_label("Station on this page").select_option(station)
    points = grid.get_by_role("button")
    export = page.get_by_role("button", name="GeoJSON")
    packet = page.get_by_role("button", name="Open packet")

    def empty() -> None:
        expect(packet).to_be_visible()
        until(page, "node => node.clientWidth > 0", arg=grid.element_handle())
        expect(points).to_have_count(0)
        expect(packet).to_be_disabled()
        expect(export).to_be_disabled()
        assert parse_qs(urlsplit(page.url).fragment.partition("?")[2])["replay"] == [cutoff]

    empty()
    page.reload()
    empty()
    slider.press("ArrowRight")
    expect(points).to_have_count(1)
    with page.expect_download() as saved:
        export.click()
    [fix] = json.loads(saved.value.path().read_bytes())["features"]
    assert fix["properties"]["t"].startswith("2025-01-03T00:00:20")

    # Narrow to just the first report. Scrubbing back must restore the empty state.
    query = {**_FILTERS, "to": "2025-01-03T00:00:25Z", "station": station, "replay": cutoff}
    page.goto(viewer.url + "#/map?" + urlencode(query))
    empty()
    page.get_by_role("button", name="Play", exact=True).click()
    expect(points).to_have_count(1)
    expect(packet).to_be_enabled()
    slider.press("Home")
    empty()
    page.get_by_role("button", name="Next point").click()
    expect(points).to_have_count(1)
    expect(export).to_be_enabled()
    slider.press("Home")
    empty()
    page.get_by_label("Days with reports (UTC)").select_option(label="2025-01-03")
    expect(points).to_have_count(1)
    page.goto(viewer.url + "#/map?" + urlencode(_FILTERS))
    expect(points).to_have_count(7)


def check(page: Page, viewer: Viewer) -> None:
    opener = _start(page, viewer)
    with page.expect_response(
        lambda r: (
            r.url.endswith("/map.pmtiles")
            and r.request.headers.get("range", "").startswith("bytes=0-")
        )
    ) as header:
        opener.click()
    assert header.value.status == 206
    assert header.value.headers["content-range"].startswith("bytes 0-")
    _kept(page)
    grid = page.get_by_role("region", name=re.compile("^Position grid"))
    dots = grid.get_by_role("button", name=re.compile("^Open point:"))
    unknown = grid.get_by_role("button", name=re.compile("^Open point: Unknown sender"))
    expect(dots).to_have_count(7)
    expect(unknown).to_have_count(2)
    expect(grid.get_by_text(re.compile("OpenStreetMap"))).to_be_visible()
    _theme(page, grid, unknown.last, viewer)
    _move(page, grid, unknown)
    # Two line segments, each for one sender. Neither draws across the gap or the unknowns.
    lines = grid.locator("svg line")
    expect(lines).to_have_count(2)
    assert (
        lines.evaluate_all("nodes => new Set(nodes.map(n => getComputedStyle(n).stroke)).size") == 2
    )
    for label in (made.A, made.B):
        sender = page.get_by_role("link", name=f"{label} on DMR radio")
        expect(sender).to_be_visible()
        _dated_identity(sender)
    expect(page.get_by_text(re.compile("Trails stop at gaps over 6 hours"))).to_contain_text(
        "1 gap"
    )
    _open(page, lambda node: node.click(), unknown.first, viewer)
    page.get_by_role("button", name="Close details").click()

    _playback(page, grid)
    _layers(page, grid)
    _before_first(page, viewer, grid)
    station = page.get_by_label("Station on this page")
    requests = []
    page.on("request", lambda r: requests.append(urlsplit(r.url).path))
    station.focus()
    station.select_option(f"dmr-radio::{made.B}")
    expect(dots).to_have_count(2)
    assert "/api/v1/positions" not in requests, "station selection fetched positions again"
    expect(station).to_be_focused()
    expect(page.get_by_role("complementary", name="Stations on this page")).to_contain_text(
        "2 points"
    )
    expect(unknown).to_have_count(0)
    # The smaller extent is fit again to the stage, not drawn at the original coordinates.
    xs = dots.evaluate_all("nodes => nodes.map(n => parseFloat(n.style.left))")
    assert max(xs) - min(xs) > 45
    step = page.get_by_role("button", name="Next point")
    heard = page.get_by_role("status").filter(has_text="Point ")
    expect(heard).to_contain_text("Point 1 of 2")
    earlier = heard.inner_text()
    # The selected station starts on the oldest point. Zoom should keep that point fixed.
    oldest = _on_grid(dots.last, grid)
    page.get_by_role("button", name="Zoom in").click()
    expect(dots).to_have_count(1)
    assert math.dist(oldest, _on_grid(dots.first, grid)) < 1
    step.click()
    expect(heard).to_contain_text("Point 2 of 2")
    expect(dots.first).to_be_in_viewport()
    assert earlier.rsplit(": ", 1)[1] < heard.inner_text().rsplit(": ", 1)[1]
    expect(step).to_be_disabled()
    page.get_by_role("link", name="List", exact=True).click()
    _kept(page)
    expect(page.get_by_role("table", name="Position reports").locator("tbody tr")).to_have_count(2)
    expect(station).to_have_value(f"dmr-radio::{made.B}")
    # Leaving the map removes its shortcuts, including station isolation.
    page.get_by_role("link", name="List", exact=True).focus()
    page.keyboard.press("i")
    expect(station).to_have_value(f"dmr-radio::{made.B}")
    requests.clear()
    station.select_option("")
    expect(page.get_by_role("table", name="Position reports").locator("tbody tr")).to_have_count(7)
    assert "/api/v1/positions" not in requests
    page.go_back()
    expect(dots).to_have_count(1)
    expect(station).to_have_value(f"dmr-radio::{made.B}")
    page.go_forward()
    expect(station).to_have_value("")
    station.select_option(f"dmr-radio::{made.B}")
    page.get_by_role("navigation", name="Position view").get_by_role("link", name="Map").click()
    _kept(page)
    expect(dots).to_have_count(2)
    requests.clear()
    station.select_option("")
    expect(dots).to_have_count(7)
    assert "/api/v1/positions" not in requests
    assert "station=" not in page.url
    query = urlencode({**_FILTERS, "from": "2025-03-01T00:00:00Z", "to": "2025-03-02T00:00:00Z"})
    page.goto(viewer.url + "#/map?" + query)
    lines = grid.locator("svg line")
    expect(lines.first).to_be_attached()
    overview = lines.count()
    assert 0 < overview < 119
    page.get_by_role("button", name="Zoom in").click()
    until(
        page,
        "([node,n]) => node.querySelectorAll('line').length > n",
        arg=[grid.element_handle(), overview],
    )
    station.select_option(f"dmr-radio::{made.A}")
    expect(lines).to_have_count(119)
    _crowded(page, viewer, lambda node: node.click(), False)
    _attribution(page, viewer, lambda node: node.click())


def _attribution(page: Page, viewer: Viewer, activate) -> None:
    grid = page.get_by_role("region", name=re.compile("^Position grid"))
    for protocol, label in (("ysf", owners.FUSION), ("dmr-lrrp", owners.HANDSET)):
        query = urlencode(
            {"receiver": owners.RECEIVER, "from": owners.START.isoformat(), "q": f"type:{protocol}"}
        )
        page.goto(viewer.url + "#/map?" + query)
        expect(grid.locator("svg line")).to_have_count(1)
        expect(grid.get_by_role("button", name=re.compile(f"^Open point: {label}"))).to_have_count(
            2
        )
    handset = grid.get_by_role("button", name=re.compile(f"^Open point: {owners.HANDSET}"))
    expect(handset.last).to_have_attribute(
        "data-tip", re.compile(r"Vertical speed -1\.5 m/s.*Height accuracy 4 m")
    )
    activate(page.get_by_role("link", name="List", exact=True))
    table = page.get_by_role("table", name="Position reports")
    expect(table.get_by_role("cell", name="-1.5 m/s", exact=True)).to_be_visible()
    expect(table.get_by_role("cell", name="4 m", exact=True)).to_be_visible()
    expect(table.get_by_role("cell", name="0 m/s", exact=True)).to_be_visible()


def _tile_reads(page: Page) -> None:
    _map_file.write_bytes(_archive(whole_level=True))
    archive = page.evaluate_handle("""async () => {
        const { localArchive } = await import('/screens/map/archive.js');
        return localArchive(new AbortController().signal);
    }""")
    ranges = []
    page.on(
        "request",
        lambda r: ranges.append(r.headers["range"]) if r.url.endswith("/map.pmtiles") else None,
    )

    def read(indices: list[int]) -> int:
        ranges.clear()
        assert archive.evaluate(
            """async (archive, ids) => {
            for (const i of ids) {
                const tile = await archive.read(4, i % 16, Math.floor(i / 16));
                if (!tile?.data.byteLength) return false;
            }
            return true;
        }""",
            indices,
        )
        return len(ranges)

    assert read(list(range(64))) == 64
    assert read([0, 64]) == 1
    assert read([0]) == 0, "the most recently reused tile was evicted"
    assert read([1]) == 1, "the least recently used tile was not evicted"


def keyboard(page: Page, viewer: Viewer) -> None:
    button = _start(page, viewer)

    def enter(node: Locator) -> None:
        viewer.tab_to(page, node)
        page.keyboard.press("Enter")

    assets: list[str] = []
    page.on("request", lambda request: assets.append(urlsplit(request.url).path))
    _map_file.unlink()  # the optional archive has gone since the server started
    with page.expect_response(lambda r: r.url.endswith("/map.pmtiles")) as missing:
        enter(button)
    assert missing.value.status == 204
    expect(page.get_by_role("button", name=re.compile("^Open point:"))).to_have_count(7)
    expect(page.get_by_text(re.compile("OpenStreetMap"))).not_to_be_visible()
    expect(page.get_by_role("status").filter(has_text="No local map")).to_be_visible()
    assert assets.count("/api/v1/map.pmtiles") == 1
    assert not any(path.endswith("/vendor/map.js") for path in assets)
    _kept(page)
    enter(page.get_by_role("link", name="List", exact=True))
    _kept(page)
    table = page.get_by_role("table", name="Position reports")
    expect(table.get_by_role("row")).to_have_count(8)
    expect(table.get_by_text("Handset location", exact=True)).to_have_count(7)
    _dated_identity(table.get_by_role("link", name=f"{made.A} on DMR radio").first)
    expect(table.get_by_text("unknown", exact=True)).to_have_count(18)
    enter(table.get_by_role("link", name="Height"))
    expect(table.get_by_role("columnheader", name="Height")).to_have_attribute(
        "aria-sort", "ascending"
    )
    expect(table.locator("tbody tr").first.get_by_text("0 m", exact=True)).to_be_visible()
    expect(table.get_by_role("link", name="Height")).to_be_focused()
    page.keyboard.press("Enter")
    expect(table.get_by_role("columnheader", name="Height")).to_have_attribute(
        "aria-sort", "descending"
    )
    expect(table.get_by_role("link", name="Height")).to_be_focused()
    _open(page, enter, table.get_by_role("button").first, viewer)
    enter(page.get_by_role("button", name="Close details"))
    expect(table).to_be_visible()
    # An extract with a readable signature but no directory must not break the grid.
    _map_file.write_bytes(_archive()[:8])
    _crowded(page, viewer, enter, True)
    expect(page.get_by_role("status").filter(has_text="Cannot read the local map")).to_be_visible()
    _tile_reads(page)
    _attribution(page, viewer, enter)
