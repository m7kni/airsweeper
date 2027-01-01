"""Measure an alternating invented carrier through the real clip server and share a bookmark."""

from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from urllib.parse import parse_qs, urlsplit

import numpy as np
from playwright.sync_api import Page, expect
from sigmf import sigmffile

from airsweeper.synth.base import fm
from airsweeper.viewer.edits import items
from tests.viewer.data import servers
from tests.viewer.test_edits import World
from tests.viewer.test_signal import CENTRE, RATE, Bench, Cut, digest, message, tone
from tools.viewer.check_search import prepare
from tools.viewer.run import Viewer, _run

if TYPE_CHECKING:
    from airsweeper.viewer.settings import Settings


FIRST = 20 * RATE


def _keyed(t: np.ndarray) -> np.ndarray:
    # Twenty samples per symbol at the stored rate. The recording clock runs four times faster.
    frequency = np.where(np.arange(len(t)) // 20 % 2, 1800.0, -1800.0)
    return 0.002 * fm(frequency, 24000)


def _fractional(t: np.ndarray) -> np.ndarray:
    # A symbol lasts 20 and 5/6 samples. Rounding each period loses ten bits per second.
    symbols = np.arange(len(t)) * 1200 // 25000
    return 0.002 * fm(np.where(symbols % 2, 1800.0, -1800.0), 25000)


def _input(page: Page, viewer: Viewer, name: str, value: int | str) -> None:
    target = page.get_by_label(name, exact=True)
    viewer.tab_to(page, target)
    page.keyboard.press("ControlOrMeta+a")
    page.keyboard.type(str(value))
    expect(target).to_have_value(str(value))


def _direct_picker(page: Page, viewer: Viewer, rec: str, keyboard: bool) -> None:
    screen = "Measure" if keyboard else "Compare"
    page.goto(f"{viewer.url}#/home", wait_until="commit")
    # Open the palette as soon as the sidebar shows up. The first page may still be loading.
    expect(page.locator("#side").get_by_role("link", name="Workbench")).to_be_visible()
    page.keyboard.press("ControlOrMeta+k")
    command = page.get_by_role("searchbox", name="Find a command")
    # Wait for the actual Home render, not just its sidebar link. The first arrival must
    # not dismiss a palette that already took the focus.
    expect(page.locator("#view h1")).to_have_text("Home")
    expect(command, "Command palette lost focus on the first arrival").to_be_focused()
    page.keyboard.type(screen)
    expect(page.get_by_role("link", name=screen, exact=True)).to_be_visible()
    page.keyboard.press("Enter")
    expect(page.get_by_role("heading", name="Choose retained clips")).to_be_visible()
    for side, clip_number in (("A", 1),) if keyboard else (("A", 1), ("B", 2)):
        group = page.get_by_role("group", name=f"Choose signal {side}")
        recording = group.get_by_role("combobox", name="Recording")
        expect(recording.locator(f'option[value="{rec}"]')).to_have_count(1)
        position = recording.locator("option").evaluate_all(
            "(options, rec) => options.findIndex(option => option.value === rec)", rec
        )
        viewer.tab_to(page, recording)
        page.keyboard.press("Home")
        for _ in range(position):
            page.keyboard.press("ArrowDown")
        page.keyboard.press("Enter")
        clips = group.get_by_role("combobox", name="Retained clip")
        expect(clips.locator("option")).to_have_count(4)
        viewer.tab_to(page, clips)
        for _ in range(clip_number):
            page.keyboard.press("ArrowDown")
        page.keyboard.press("Enter")
    viewer.tab_to(page, page.get_by_role("button", name=f"{screen} selected clips"))
    page.keyboard.press("Enter")
    for side, start in (("A", FIRST),) if keyboard else (("A", FIRST), ("B", 25 * RATE)):
        expect(
            page.get_by_role("region", name=f"Signal {side}").get_by_label("Start sample")
        ).to_have_value(str(start))


def _tab(page: Page, viewer: Viewer, current: str, destination: str, keyboard: bool) -> None:
    tabs = page.get_by_role("navigation", name="Workbench views")
    expect(tabs, "Workbench navigation is missing").to_be_visible()
    active = tabs.get_by_role("link").and_(tabs.locator('[aria-current="page"]'))
    expect(active).to_have_text(current)
    target = tabs.get_by_role("link", name=destination, exact=True)
    if keyboard:
        viewer.tab_to(page, target)
        page.keyboard.press("Enter")
    else:
        target.click()
    expect(active).to_have_text(destination)
    expect(page.locator("#side").get_by_role("link", name="Workbench")).to_have_attribute(
        "aria-current", "page"
    )


def _keys(page: Page, viewer: Viewer, rec: str, key: str) -> None:
    page.goto(f"{viewer.url}#/workbench?key={key}&recording={rec}&first={FIRST}&samples=1920")
    target = page.get_by_role("link", name="Measure this range")
    expect(target).to_be_visible()
    viewer.tab_to(page, target)
    reads = []

    def record(response):
        if urlsplit(response.url).path.endswith(("/measure", "/redraw", "/trace")):
            reads.append(response)

    page.on("response", record)
    page.keyboard.press("Enter")
    expect(page.get_by_label("Start sample")).to_have_value(str(FIRST))
    page.remove_listener("response", record)
    assert len(reads) == 1, [urlsplit(r.url).path for r in reads]
    trace = reads[0].json()["trace"]
    assert (trace["first"], trace["samples"]) == (FIRST, 1920)
    for label, low, high in (
        ("Start sample", FIRST, FIRST + 1919),
        ("Stop sample", FIRST + 1, FIRST + 1920),
        ("Lower Hz", CENTRE - 5000, CENTRE + 4999),
        ("Upper Hz", CENTRE - 4999, CENTRE + 5000),
    ):
        control = page.get_by_label(label, exact=True)
        expect(control).to_have_attribute("min", str(low))
        expect(control).to_have_attribute("max", str(high))
    # Read the edges from the returned frequency trace, not a hard-coded elapsed time.
    high = [f is not None and f > CENTRE for f in trace["frequency_hz"]]
    edges = [i for i in range(1, len(high)) if high[i] != high[i - 1]]
    assert len(edges) == 23
    start, stop = [FIRST + round(edges[i] * trace["point_seconds"] * RATE) for i in (3, 19)]
    symbols = page.get_by_label("Symbols", exact=True)
    result = page.get_by_label("Rate estimate")
    expect(symbols).to_have_value("")
    expect(result).to_have_text("")
    _input(page, viewer, "Start sample", start)
    _input(page, viewer, "Stop sample", stop - 1)
    page.keyboard.press("ArrowUp")
    expect(page.get_by_label("Stop sample")).to_have_value(str(stop))
    _input(page, viewer, "Lower Hz", CENTRE - 2500)
    _input(page, viewer, "Upper Hz", CENTRE + 2500)
    expect(result).to_have_text("")
    _input(page, viewer, "Symbols", 16)
    estimate = float(result.inner_text().split()[1])
    uncertainty = int(result.inner_text().split("±")[1].rstrip(")"))
    assert abs(estimate - 1200) <= uncertainty <= 16
    positions = page.locator(".ms-divisions").evaluate(
        "p => p.getAttribute('d').split('M').slice(1).map(line => parseFloat(line.split(' ')[1]))"
    )
    assert len(positions) == 17 and positions[0] < positions[-1]
    np.testing.assert_allclose(positions, np.linspace(positions[0], positions[-1], 17))
    page.reload()
    expect(symbols).to_have_value("16")
    expect(page.get_by_label("Start sample")).to_have_value(str(start))
    expect(page.get_by_label("Lower Hz")).to_have_value(str(CENTRE - 2500))
    _input(page, viewer, "Bookmark note", "Alternating levels")
    viewer.tab_to(page, page.get_by_role("button", name="Save bookmark"))
    page.keyboard.press("Enter")
    expect(page.get_by_role("link", name="Permanent link")).to_be_visible()
    page.reload()
    expect(symbols).to_have_value("16")
    expect(page.get_by_label("Start sample")).to_have_value(str(start))
    expect(page.get_by_label("Stop sample")).to_have_value(str(stop))
    expect(page.get_by_label("Bookmark note")).to_have_value("Alternating levels")
    assert float(result.inner_text().split()[1]) == estimate


def _compare(page: Page, viewer: Viewer, rec: str, keys: list[str]) -> None:
    for side, key in zip("AB", keys, strict=True):
        page.goto(f"{viewer.url}#/home?item={key}&rec={rec}")
        panel = page.get_by_role("complementary", name="Details")
        panel.locator("summary", has_text="More actions").click()
        panel.get_by_role("button", name="Pin for comparison").click()
        if side == "B":
            expect(page.get_by_role("dialog")).to_contain_text("150.000 MHz")
        page.get_by_role("button", name=f"Pin {side}", exact=True).click()
        if side == "A":
            page.reload()
    a, b = [page.get_by_role("region", name=f"Signal {side}") for side in "AB"]
    expect(a.get_by_label("Start sample")).to_have_value(str(FIRST))
    expect(b.get_by_label("Start sample")).to_have_value(str(25 * RATE))
    expect(page.get_by_role("status").get_by_text("2 pins", exact=True)).to_be_visible()
    page.get_by_role("button", name="Clear pins").click()
    expect(page.get_by_role("status").get_by_text("0 pins", exact=True)).to_be_visible()
    expect(b.get_by_label("Start sample")).to_have_value(str(25 * RATE))
    for width, height in ((1500, 950), (1920, 1080)):
        page.set_viewport_size({"width": width, "height": height})
        for side_panel in (a, b):
            expect(side_panel.locator("canvas")).to_be_in_viewport(ratio=1)
            expect(side_panel.get_by_role("button", name="Apply")).to_be_in_viewport(ratio=1)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    reads = []
    page.on("request", lambda r: reads.append(r.url) if "/clip.sigmf-data?" in r.url else None)
    a.get_by_text("Inspect samples").click()
    expect(a).to_contain_text("1200 baud")
    bits = a.get_by_label("Sliced bits")
    assert bits.input_value().startswith("01010101")
    original = "01010101"
    bits.fill(original)
    working = a.get_by_label("Working bits")
    a.get_by_role("button", name="Keep for comparison").click()
    a.get_by_label("Transform", exact=True).select_option("Invert")
    a.get_by_role("button", name="Transform bits").click()
    expect(a.get_by_label("Aligned XOR")).to_contain_text("11111111")
    expect(bits).to_have_value(original)
    inverted = original.translate(str.maketrans("01", "10"))
    expect(working).to_have_value(inverted)
    a.get_by_label("Transform", exact=True).select_option("Manchester")
    a.get_by_role("button", name="Transform bits").click()
    expect(working).to_have_value(inverted[::2])
    undo = a.get_by_role("button", name="Undo transform")
    redo = a.get_by_role("button", name="Redo transform")
    undo.click()
    expect(working).to_have_value(inverted)
    redo.click()
    expect(working).to_have_value(inverted[::2])
    undo.click()
    a.get_by_label("Transform", exact=True).select_option("Differential")
    a.get_by_role("button", name="Transform bits").click()
    expect(working).to_have_value("1" * (len(original) - 1))
    expect(redo).to_be_disabled()
    bits.fill("010000010100001010000011")
    expect(undo).to_be_disabled()
    a.get_by_label("Field format").fill("ID:16h SUM:8u")
    expect(a.get_by_text("ID = 0x4142 · SUM = 131")).to_be_visible()
    expect(a.get_by_text("Possible checks: Sum-8")).to_be_visible()
    bits.fill("10101")
    a.get_by_label("Field format").fill("")
    a.get_by_label("Bits per row").fill("2")
    a.get_by_label("Preamble or sync word").fill("101")
    expect(a.get_by_label("Preamble matches")).to_have_text("2 matches at bit 0, 2")
    pixels = a.get_by_role("img", name="Bit raster").evaluate("""canvas => {
        const ctx = canvas.getContext('2d');
        const row = y => [...ctx.getImageData(0, y, canvas.width, 1).data];
        return [canvas.width, canvas.height, row(0), row(1), row(2)];
    }""")
    assert pixels[:2] == [2, 3] and pixels[2] == pixels[3]
    assert pixels[2][:3] != pixels[2][4:7] and pixels[4][-1] == 0
    # CRC-8/SMBUS of ASCII 123456789 is F4. Add framing outside the octets.
    message = "".join(f"{byte:08b}" for byte in b"123456789" + bytes([0xF4]))
    bits.fill(f"001{message}11")
    a.get_by_label("Check start bit").fill("3")
    a.get_by_label("Check end bit (exclusive)").fill("83")
    expect(a.get_by_label("Slice checks")).to_contain_text("CRC-8/SMBUS")
    a.get_by_label("Check start bit").fill("2")
    expect(a.get_by_label("Slice checks")).not_to_contain_text("CRC-8/SMBUS")
    if path := os.getenv("MEASURE_SHOTS"):
        page.screenshot(path=Path(path) / f"bits-{viewer.theme}.png", full_page=True)
    a.get_by_label("Eye rate (baud)").fill("1200")
    for title in (
        "Amplitude",
        "Instantaneous frequency",
        "Phase",
        "IQ constellation",
        "Eye diagram",
    ):
        expect(a.get_by_role("img", name=title)).to_be_visible()
    with page.expect_response(lambda r: "/trace?" in r.url and "width=9000" in r.url) as filtered:
        a.get_by_label("Lower Hz").fill(str(CENTRE - 3000))
    assert filtered.value.json()["width_hz"] == 9000
    expect(a.get_by_role("img", name="Amplitude")).to_be_visible()
    assert len(reads) == 1
    with (
        page.expect_download() as download,
        page.expect_response(lambda r: "/cut.tar?" in r.url) as cut,
    ):
        a.get_by_role("button", name="Download between cursors").click()
    assert download.value.suggested_filename == "cut.tar"
    band = parse_qs(urlsplit(cut.value.url).query)
    assert band["low"] == [str(CENTRE - 3000)] and band["high"] == [str(CENTRE + 6000)]
    a.get_by_role("button", name="Run all readers").click()
    expect(a).to_contain_text("pocsag, flex, dsc-vhf, lj1200, packet-fec", timeout=15000)
    if path := os.getenv("MEASURE_SHOTS"):
        page.screenshot(path=Path(path) / f"plots-{viewer.theme}.png", full_page=True)
    b.get_by_text("Inspect samples").click()
    # Start both in one task, before either short preview can end.
    listens = page.get_by_role("button", name="Listen to clip")
    expect(listens).to_have_count(2)
    active = listens.evaluate_all("""buttons => {
        for (const button of buttons) button.click();
        return buttons.map(button => Boolean(button.parentElement.querySelector('audio').srcObject));
    }""")
    assert active == [False, True], "only the second preview may play"
    b.get_by_text("Inspect samples").click()
    a.get_by_text("Inspect samples").click()
    a.get_by_label("Lower Hz").fill(str(CENTRE - 6000))
    page.evaluate("window.scrollTo(0, 0)")
    b.get_by_label("Span (ms)").fill("28")
    b.get_by_role("button", name="Apply").click()
    expect(b.get_by_label("Stop sample")).to_have_value(str(25 * RATE + 2688))
    # A rejected span must not change either measurement.
    a.get_by_label("Offset (ms)").fill("10")
    a.get_by_role("button", name="Apply").click()
    expect(a.get_by_label("Start sample")).to_have_value(str(FIRST))
    expect(b.get_by_label("Start sample")).to_have_value(str(25 * RATE))
    a.get_by_label("Offset (ms)").fill("0")
    a.get_by_role("button", name="Apply").click()
    for label in ("Time offset", "Frequency scale", "Contrast"):
        page.get_by_role("checkbox", name=f"{label}: independent").check()
    a.get_by_label("Offset (ms)").fill("1")
    a.get_by_label("Span (ms)").fill("18")
    a.get_by_label("Width (Hz)").fill("8000")
    a.get_by_label("Contrast").fill("1.5")
    a.get_by_role("button", name="Apply").click()
    expect(b.get_by_label("Offset (ms)")).to_have_value("1")
    expect(b.get_by_label("Width (Hz)")).to_have_value("8000")
    expect(b.get_by_label("Contrast")).to_have_value("1.5")
    expect(b.get_by_label("Start sample")).to_have_value(str(25 * RATE + 96))
    expect(a.get_by_label("Start sample")).to_have_value(str(FIRST + 96))
    box = a.locator("canvas").bounding_box()
    assert box
    for x, y, dx, dy in (
        (0.25, 0, 0, 0.1),
        (0.25, 1, 0, -0.1),
        (0, 0.5, 0.15, 0),
        (1, 0.5, -0.15, 0),
    ):
        page.mouse.move(
            box["x"] + max(2, min(box["width"] - 2, x * box["width"])),
            box["y"] + max(2, min(box["height"] - 2, y * box["height"])),
        )
        page.mouse.down()
        page.mouse.move(box["x"] + (x + dx) * box["width"], box["y"] + (y + dy) * box["height"])
        page.mouse.up()
    assert (
        FIRST + 96
        < int(a.get_by_label("Start sample").input_value())
        < int(a.get_by_label("Stop sample").input_value())
        < FIRST + 1824
    )
    assert (
        CENTRE - 4000
        < int(a.get_by_label("Lower Hz").input_value())
        < int(a.get_by_label("Upper Hz").input_value())
        < CENTRE + 4000
    )
    a.get_by_label("Symbols").fill("13")
    expect(b.get_by_label("Symbols")).to_have_value("")
    start = a.get_by_label("Start sample").input_value()
    with closing(page.context.new_page()) as other:
        other.goto(page.url)
        other_a = other.get_by_role("region", name="Signal A")
        expect(other_a.get_by_label("Symbols")).to_have_value("13")
        expect(other_a.get_by_label("Start sample")).to_have_value(start)
        expect(other_a.get_by_label("Span (ms)")).to_have_value("18")
        expect(other.get_by_role("checkbox", checked=True)).to_have_count(3)
        other.get_by_role("checkbox", name="Span: independent").check()
        other_b = other.get_by_role("region", name="Signal B")
        expect(other_b.get_by_label("Span (ms)")).to_have_value("18")
        other_a.get_by_label("Offset (ms)").fill("13")
        other_a.get_by_role("button", name="Apply").click()
        problem = other.get_by_role("alert").filter(has_text="Signal B:")
        expect(problem).to_have_count(1)
        expect(other.get_by_role("main").get_by_role("alert").and_(problem)).to_be_visible()
        expect(other_b.get_by_label("Offset (ms)")).to_have_value("1")
        other.reload()
        expect(other.get_by_role("checkbox", checked=True)).to_have_count(4)
        expect(other_a.get_by_label("Offset (ms)")).to_have_value("1")
        expect(other_b.get_by_label("Span (ms)")).to_have_value("18")
    page.get_by_label("Bookmark note").fill("Two carriers")
    page.get_by_role("button", name="Save bookmark").click()
    expect(page.get_by_role("link", name="Permanent link")).to_be_visible()
    expect(a.get_by_label("Symbols")).to_have_value("13")
    expect(b.get_by_label("Start sample")).to_have_value(str(25 * RATE + 96))


def _run_signal(page: Page, viewer: Viewer, keyboard: bool) -> None:
    browser = page.context.browser
    assert browser
    prepare(viewer)
    with TemporaryDirectory() as temp:
        folder = Path(temp)
        dsn = viewer.pg.info.dsn
        settings = SimpleNamespace(read_dsn=dsn, edit_dsn=dsn)
        world = World(viewer.pg, folder, folder / "viewer.toml", cast("Settings", settings))
        bench = Bench(world, folder / "sets")
        bench.load(message(20, seconds=0.02), message(25, seconds=0.02), message(30), alone=True)
        bench.write(
            [
                Cut(20, 0.04, rate=24000, wave=_keyed),
                Cut(25, 0.03, rate=24000, wave=tone(800, -60)),
                Cut(30, 1, rate=25000, wave=_fractional),
            ],
            info={"recording_uid": digest("recording 1")},
        )
        with ThreadPoolExecutor(1) as pool:
            assert pool.submit(bench.read).result(90)
        rec = bench.recording().hex
        keys = [bench.keys[f"{CENTRE} {n}"] for n in (20, 25)]
        page.goto(f"{viewer.url}#/measure?key={keys[0]}&recording={rec}")
        expect(page.get_by_text("Measuring needs", exact=False)).to_be_visible()
        roots = "[viewer.roots.clips]\nprefix='/invented/sets'\nfolder='sets'\n"
        with servers.viewer(folder, servers.as_reader(dsn), roots, edit=dsn) as url:
            configured = Viewer(url, viewer.theme, viewer.pg)
            links = []

            def first(other: Page, env: Viewer) -> None:
                _direct_picker(other, env, rec, keyboard)
                tool = "Measure" if keyboard else "Compare"
                # A clip address is local to its tool. The Spectrum tab must open the
                # recording chooser, not reuse that tool's clip, cursors or comparison side.
                _tab(other, env, tool, "Spectrum", keyboard)
                expect(other).to_have_url(f"{env.url}#/workbench")
                expect(other.get_by_role("heading", name="Signal workbench")).to_be_visible()
                _tab(other, env, "Spectrum", "Bookmarks", keyboard)
                expect(other).to_have_url(f"{env.url}#/bookmarks")
                expect(
                    other.get_by_role("status").filter(has_text="No saved bookmarks")
                ).to_be_visible()
                _tab(other, env, "Bookmarks", tool, keyboard)
                expect(other.get_by_role("heading", name="Choose retained clips")).to_be_visible()
                if keyboard:
                    key = bench.keys[f"{CENTRE} 30"]
                    other.goto(f"{env.url}#/measure?key={key}&recording={rec}")
                    summary = other.get_by_text("Inspect samples")
                    env.tab_to(other, summary)
                    other.keyboard.press("Enter")
                    expect(other.get_by_label("Sliced bits")).to_have_value("01" * 600)
                    _keys(other, env, rec, keys[0])
                else:
                    _compare(other, env, rec, keys)
                links.append(other.url)

            def second(other: Page, env: Viewer) -> None:
                reads = []
                other.on("request", lambda request: reads.append(urlsplit(request.url)))
                other.goto(links[0])
                a = other.get_by_role("region", name="Signal A")
                expect(a.get_by_label("Symbols")).to_have_value("16" if keyboard else "13")
                other.reload()
                expect(a.get_by_label("Symbols")).to_have_value("16" if keyboard else "13")
                tool = "Measure" if keyboard else "Compare"
                _tab(other, env, tool, "Bookmarks", keyboard)
                expect(other).to_have_url(f"{env.url}#/bookmarks")
                saved = other.get_by_role("list", name="Saved bookmarks").get_by_role(
                    "link", name="Alternating levels" if keyboard else "Two carriers"
                )
                if keyboard:
                    env.tab_to(other, saved)
                    other.keyboard.press("Enter")
                else:
                    saved.click()
                expect(other).to_have_url(links[0])
                expect(a.get_by_label("Symbols")).to_have_value("16" if keyboard else "13")
                for i, side in enumerate(
                    [a] if keyboard else [a, other.get_by_role("region", name="Signal B")]
                ):
                    href = side.get_by_role("link", name="Workbench").get_attribute("href")
                    assert href and f"key={moved[i]}" in href and f"recording={rec}" in href
                    for label in ("SigMF samples", "SigMF metadata"):
                        href = side.get_by_role("link", name=label).get_attribute("href")
                        assert href and parse_qs(urlsplit(href).query)["guard"] == [moved[i]]
                    assert any(
                        r.path == f"/api/v1/recordings/{rec}/measure"
                        and parse_qs(r.query).get("guard") == [moved[i]]
                        for r in reads
                    )
                if keyboard:
                    env.tab_to(other, a.get_by_role("link", name="Workbench"))
                    with other.expect_response(lambda r: "/redraw?" in r.url) as raw:
                        other.keyboard.press("Enter")
                    assert parse_qs(urlsplit(raw.value.url).query)["guard"] == [moved[0]]
                    assert raw.value.json()["first"] == FIRST
                    expect(
                        other.get_by_role("status").filter(has_text="Raw samples")
                    ).to_be_visible()
                    return
                b = other.get_by_role("region", name="Signal B")
                expect(b.get_by_label("Contrast")).to_have_value("1.5")
                expect(b.get_by_label("Start sample")).to_have_value(str(25 * RATE + 96))
                expect(other.get_by_role("checkbox", name="Time offset: locked")).to_be_checked()
                with other.expect_download() as data:
                    b.get_by_role("link", name="SigMF samples").click()
                with other.expect_download() as downloaded:
                    other.get_by_role("link", name="Saved B").click()
                for file in (data.value, downloaded.value):
                    file.save_as(folder / file.suggested_filename)
                pair = sigmffile.fromfile(str(folder / downloaded.value.suggested_filename))
                pair.validate()
                assert pair.sample_count == 720
                meta = json.loads(downloaded.value.path().read_bytes())
                [mark] = meta["annotations"]
                assert mark["core:comment"] == "Two carriers"
                assert (mark["core:sample_start"], mark["core:sample_count"]) == (24, 672)
                assert mark["core:freq_lower_edge"] == CENTRE - 4000
                assert "airsweeper:file" not in meta["global"]
                other.goto(f"{env.url}#/tags?tab=history")
                other.get_by_role("link", name="Two carriers").click()
                expect(other).to_have_url(links[0])
                expect(b.get_by_label("Start sample")).to_have_value(str(25 * RATE + 96))

            name = "measure" if keyboard else "compare"
            path = "keyboard" if keyboard else "check"
            folder_name = os.getenv("MEASURE_SHOTS")
            shot = Path(folder_name) / f"{name}-{viewer.theme}.png" if folder_name else None
            _run(first, path, browser, configured, None)
            # Both new decodes start beyond the retained cuts. Reopen the original address.
            moved = [digest(f"later {key}") for key in keys]
            with viewer.pg.transaction():
                for old, new in zip(keys, moved, strict=True):
                    viewer.pg.execute(
                        """UPDATE radio.event SET t=t+interval '100 milliseconds',
                        sample_start=sample_start+%s,uid=%s,event_key_bytes=decode(%s,'hex') WHERE event_key=%s""",
                        (RATE // 10, new[:32], new, old),
                    )
            with ThreadPoolExecutor(1) as pool:
                pool.submit(world.run, items.relink).result(90)
            _run(second, path, browser, configured, shot)


def keyboard(page: Page, viewer: Viewer) -> None:
    _run_signal(page, viewer, True)


def check(page: Page, viewer: Viewer) -> None:
    _run_signal(page, viewer, False)
